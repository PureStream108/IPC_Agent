//! Native Python bindings for IPC SDK.
use ipc_sdk::{
    Client, Message, ModelConfig, Protocol, RequestOptions, SdkError, Session, TextEvent, Uuid,
};
use pyo3::{exceptions::PyException, prelude::*};
use pyo3_async_runtimes::tokio::future_into_py;

pyo3::create_exception!(_native, SdkException, PyException);
fn error(e: SdkError) -> PyErr {
    let code = match e {
        SdkError::Config => "config",
        SdkError::Truncated => "truncated",
        SdkError::Storage => "storage",
        SdkError::Model | SdkError::Http(_) => "model",
        SdkError::Missing => "missing",
        SdkError::Conflict => "conflict",
        SdkError::Version => "version",
        SdkError::Cancelled => "cancelled",
        SdkError::Tool(_) => "tool",
    };
    SdkException::new_err((code, e.to_string()))
}

/// Bridges the SDK tool loop to a blocking Python callable. Tool execution is
/// the host work that keeps the GIL only while entering and leaving Python.
struct PyToolHandler(Py<PyAny>);

impl ipc_sdk::ToolHandler for PyToolHandler {
    fn execute(&self, call: ipc_sdk::ToolCall) -> ipc_sdk::ToolFuture {
        let payload = serde_json::to_string(&call).unwrap_or_default();
        let callback = Python::with_gil(|py| self.0.clone_ref(py));
        Box::pin(async move {
            tokio::task::spawn_blocking(move || {
                Python::with_gil(|py| {
                    callback
                        .call1(py, (payload,))
                        .and_then(|value| value.extract::<String>(py))
                        .map_err(|_| SdkError::Tool("tool executor failed".to_owned()))
                })
            })
            .await
            .map_err(|_| SdkError::Tool("tool executor panicked".to_owned()))?
        })
    }
}

fn options(timeout_seconds: Option<u64>, max_output_tokens: Option<u32>) -> RequestOptions {
    RequestOptions {
        timeout_seconds,
        max_output_tokens,
    }
}

#[pyfunction]
fn estimate_text_tokens(text: &str) -> usize {
    ipc_sdk::estimate_text_tokens(text)
}

#[pyfunction]
fn parse_json_object(text: &str) -> PyResult<String> {
    let value = ipc_sdk::parse_json_object(text).map_err(error)?;
    serde_json::to_string(&value).map_err(|_| error(SdkError::Model))
}

#[pyfunction]
fn message_json(role: &str, content: &str) -> PyResult<String> {
    let role = serde_json::from_value::<ipc_sdk::Role>(serde_json::Value::String(
        role.trim().to_ascii_lowercase(),
    ))
    .map_err(|_| error(SdkError::Config))?;
    serde_json::to_string(&Message::new(role, content)).map_err(|_| error(SdkError::Model))
}

#[pyfunction]
#[pyo3(signature = (protocol, model, endpoint, key, messages, tools, system=None, callback=None, timeout_seconds=None, max_output_tokens=None, headers=None, reasoning_effort=None))]
#[allow(clippy::too_many_arguments)]
fn turn_wire(
    py: Python<'_>,
    protocol: String,
    model: String,
    endpoint: String,
    key: String,
    messages: String,
    tools: String,
    system: Option<String>,
    callback: Option<Py<PyAny>>,
    timeout_seconds: Option<u64>,
    max_output_tokens: Option<u32>,
    headers: Option<String>,
    reasoning_effort: Option<String>,
) -> PyResult<Bound<'_, PyAny>> {
    let protocol: Protocol = serde_json::from_value(serde_json::Value::String(protocol))
        .map_err(|_| error(SdkError::Config))?;
    let wire: Vec<serde_json::Value> =
        serde_json::from_str(&messages).map_err(|_| error(SdkError::Config))?;
    let tools: Vec<ipc_sdk::ToolDefinition> =
        serde_json::from_str(&tools).map_err(|_| error(SdkError::Config))?;
    let options = options(timeout_seconds, max_output_tokens);
    let headers: Vec<(String, String)> = match headers {
        Some(raw) => {
            let map: std::collections::BTreeMap<String, String> =
                serde_json::from_str(&raw).map_err(|_| error(SdkError::Config))?;
            map.into_iter().collect()
        }
        None => Vec::new(),
    };
    future_into_py(py, async move {
        let model = ipc_sdk::Model::new(ModelConfig {
            protocol,
            model,
            endpoint,
            api_key: key,
            headers,
            reasoning_effort,
        })
        .map_err(error)?;
        let turn = ipc_sdk::turn_wire(&model, wire, system, tools, options, |chunk| {
            let event = match chunk {
                ipc_sdk::StreamChunk::Text(text) => TextEvent::Delta(text),
                ipc_sdk::StreamChunk::Reasoning(text) => TextEvent::Reasoning(text),
            };
            if let Some(cb) = callback.as_ref() {
                let json = serde_json::to_string(&event).map_err(|_| SdkError::Model)?;
                Python::with_gil(|py| cb.call1(py, (json,))).map_err(|_| SdkError::Cancelled)?;
            }
            Ok(())
        })
        .await
        .map_err(error)?;
        serde_json::to_string(&turn).map_err(|_| error(SdkError::Model))
    })
}

#[pyfunction]
#[pyo3(signature = (protocol, model, endpoint, key, messages, tools, executor, callback=None, max_steps=16, max_parallel_tools=4, repeated_batch_limit=8, timeout_seconds=None, max_output_tokens=None, reasoning_effort=None))]
#[allow(clippy::too_many_arguments)]
fn run_loop(
    py: Python<'_>,
    protocol: String,
    model: String,
    endpoint: String,
    key: String,
    messages: String,
    tools: String,
    executor: Py<PyAny>,
    callback: Option<Py<PyAny>>,
    max_steps: usize,
    max_parallel_tools: usize,
    repeated_batch_limit: usize,
    timeout_seconds: Option<u64>,
    max_output_tokens: Option<u32>,
    reasoning_effort: Option<String>,
) -> PyResult<Bound<'_, PyAny>> {
    let protocol: Protocol = serde_json::from_value(serde_json::Value::String(protocol))
        .map_err(|_| error(SdkError::Config))?;
    let messages: Vec<Message> =
        serde_json::from_str(&messages).map_err(|_| error(SdkError::Config))?;
    let tools: Vec<ipc_sdk::ToolDefinition> =
        serde_json::from_str(&tools).map_err(|_| error(SdkError::Config))?;
    let options = options(timeout_seconds, max_output_tokens);
    let limits = ipc_sdk::RunLimits {
        max_steps,
        max_parallel_tools,
        repeated_batch_limit,
    };
    let handler = PyToolHandler(executor);
    future_into_py(py, async move {
        let model = ipc_sdk::Model::new(ModelConfig {
            protocol,
            model,
            endpoint,
            api_key: key,
            headers: Vec::new(),
            reasoning_effort,
        })
        .map_err(error)?;
        let outcome = ipc_sdk::run_loop(
            &model,
            messages,
            &tools,
            &handler,
            limits,
            options,
            |event: TextEvent| {
                if let Some(cb) = callback.as_ref() {
                    let json = serde_json::to_string(&event).map_err(|_| SdkError::Model)?;
                    Python::with_gil(|py| cb.call1(py, (json,)))
                        .map_err(|_| SdkError::Cancelled)?;
                }
                Ok(())
            },
        )
        .await
        .map_err(error)?;
        serde_json::to_string(&outcome).map_err(|_| error(SdkError::Model))
    })
}

#[pyfunction]
#[pyo3(signature = (url, protocol, model, endpoint, key, limit, timeout_seconds=None, max_output_tokens=None, reasoning_effort=None))]
#[expect(
    clippy::too_many_arguments,
    reason = "keep Python binding arguments compatible"
)]
fn connect(
    py: Python<'_>,
    url: String,
    protocol: String,
    model: String,
    endpoint: String,
    key: String,
    limit: usize,
    timeout_seconds: Option<u64>,
    max_output_tokens: Option<u32>,
    reasoning_effort: Option<String>,
) -> PyResult<Bound<'_, PyAny>> {
    let protocol: Protocol = serde_json::from_value(serde_json::Value::String(protocol))
        .map_err(|_| error(SdkError::Config))?;
    let options = options(timeout_seconds, max_output_tokens);
    future_into_py(py, async move {
        let config = ModelConfig {
            protocol,
            model,
            endpoint,
            api_key: key,
            headers: Vec::new(),
            reasoning_effort,
        };
        Client::connect_with(&url, config, limit, options)
            .await
            .map(PyClient)
            .map_err(error)
    })
}

#[pyclass]
struct PyClient(Client);
#[pymethods]
impl PyClient {
    fn session<'p>(&self, py: Python<'p>, id: Option<String>) -> PyResult<Bound<'p, PyAny>> {
        let client = self.0.clone();
        future_into_py(py, async move {
            let session = match id {
                Some(id) => {
                    client
                        .resume(Uuid::parse_str(&id).map_err(|_| error(SdkError::Config))?)
                        .await
                }
                None => client.create_session().await,
            };
            session.map(PySession).map_err(error)
        })
    }
    fn close<'p>(&self, py: Python<'p>) -> PyResult<Bound<'p, PyAny>> {
        let client = self.0.clone();
        future_into_py(py, async move {
            client.close().await;
            Ok(())
        })
    }

    fn shadow_work_item<'p>(&self, py: Python<'p>, item: String) -> PyResult<Bound<'p, PyAny>> {
        let client = self.0.clone();
        let item: ipc_sdk::WorkItem =
            serde_json::from_str(&item).map_err(|_| error(SdkError::Config))?;
        future_into_py(py, async move {
            client.shadow_work_item(&item).await.map_err(error)?;
            Ok(())
        })
    }

    fn shadow_observation<'p>(
        &self,
        py: Python<'p>,
        scope_id: String,
        observation_id: String,
        kind: String,
        payload: String,
    ) -> PyResult<Bound<'p, PyAny>> {
        let client = self.0.clone();
        let payload: serde_json::Value =
            serde_json::from_str(&payload).map_err(|_| error(SdkError::Config))?;
        future_into_py(py, async move {
            client
                .shadow_observation(&scope_id, &observation_id, &kind, &payload)
                .await
                .map_err(error)?;
            Ok(())
        })
    }

    fn shadow_judgment<'p>(
        &self,
        py: Python<'p>,
        scope_id: String,
        item_key: String,
        verdict: String,
        reason: String,
    ) -> PyResult<Bound<'p, PyAny>> {
        let client = self.0.clone();
        future_into_py(py, async move {
            client
                .shadow_judgment(&scope_id, &item_key, &verdict, &reason)
                .await
                .map_err(error)?;
            Ok(())
        })
    }

    fn plan_tick<'p>(
        &self,
        py: Python<'p>,
        scope_id: String,
        active: usize,
        capacity: usize,
    ) -> PyResult<Bound<'p, PyAny>> {
        let client = self.0.clone();
        future_into_py(py, async move {
            let plan = client
                .plan_tick(&scope_id, active, capacity)
                .await
                .map_err(error)?;
            serde_json::to_string(&plan).map_err(|_| error(SdkError::Storage))
        })
    }

    fn work_items<'p>(&self, py: Python<'p>, scope_id: String) -> PyResult<Bound<'p, PyAny>> {
        let client = self.0.clone();
        future_into_py(py, async move {
            let items = client.work_items(&scope_id).await.map_err(error)?;
            serde_json::to_string(&items).map_err(|_| error(SdkError::Storage))
        })
    }
}

#[pyclass]
struct PySession(Session);
#[pymethods]
impl PySession {
    #[getter]
    fn id(&self) -> String {
        self.0.id().to_string()
    }
    fn history<'p>(&self, py: Python<'p>, after: i64, limit: i64) -> PyResult<Bound<'p, PyAny>> {
        let session = self.0.clone();
        future_into_py(py, async move {
            let messages = session.history(after, limit).await.map_err(error)?;
            serde_json::to_string(&messages).map_err(|_| error(SdkError::Storage))
        })
    }
    #[pyo3(signature = (text, callback=None, timeout_seconds=None, max_output_tokens=None, system=None))]
    fn send<'p>(
        &self,
        py: Python<'p>,
        text: String,
        callback: Option<Py<PyAny>>,
        timeout_seconds: Option<u64>,
        max_output_tokens: Option<u32>,
        system: Option<String>,
    ) -> PyResult<Bound<'p, PyAny>> {
        let session = self.0.clone();
        let options = options(timeout_seconds, max_output_tokens);
        let system = system
            .map(|text| vec![Message::system(text)])
            .unwrap_or_default();
        future_into_py(py, async move {
            let result = session
                .stream_with_context(&text, &system, options, |event: TextEvent| {
                    if let Some(cb) = callback.as_ref() {
                        let json = serde_json::to_string(&event).map_err(|_| SdkError::Model)?;
                        Python::with_gil(|py| cb.call1(py, (json,)))
                            .map_err(|_| SdkError::Cancelled)?;
                    }
                    Ok(())
                })
                .await
                .map_err(error)?;
            serde_json::to_string(&result).map_err(|_| error(SdkError::Model))
        })
    }
    #[pyo3(signature = (text, tools, executor, max_steps=16, max_parallel_tools=4, repeated_batch_limit=8, timeout_seconds=None, max_output_tokens=None, system=None))]
    #[allow(clippy::too_many_arguments)]
    fn run_tools<'p>(
        &self,
        py: Python<'p>,
        text: String,
        tools: String,
        executor: Py<PyAny>,
        max_steps: usize,
        max_parallel_tools: usize,
        repeated_batch_limit: usize,
        timeout_seconds: Option<u64>,
        max_output_tokens: Option<u32>,
        system: Option<String>,
    ) -> PyResult<Bound<'p, PyAny>> {
        let session = self.0.clone();
        let options = options(timeout_seconds, max_output_tokens);
        let tools: Vec<ipc_sdk::ToolDefinition> =
            serde_json::from_str(&tools).map_err(|_| error(SdkError::Config))?;
        let limits = ipc_sdk::RunLimits {
            max_steps,
            max_parallel_tools,
            repeated_batch_limit,
        };
        let system = system
            .map(|text| vec![Message::system(text)])
            .unwrap_or_default();
        let handler = PyToolHandler(executor);
        future_into_py(py, async move {
            let run = session
                .run_tools_with_context(&text, &system, &tools, &handler, limits, options, |_| {
                    Ok(())
                })
                .await
                .map_err(error)?;
            serde_json::to_string(&run).map_err(|_| error(SdkError::Model))
        })
    }
    #[pyo3(signature = (text, tools, timeout_seconds=None, max_output_tokens=None, system=None))]
    fn send_tools<'p>(
        &self,
        py: Python<'p>,
        text: String,
        tools: String,
        timeout_seconds: Option<u64>,
        max_output_tokens: Option<u32>,
        system: Option<String>,
    ) -> PyResult<Bound<'p, PyAny>> {
        let session = self.0.clone();
        let options = options(timeout_seconds, max_output_tokens);
        let tools: Vec<ipc_sdk::ToolDefinition> =
            serde_json::from_str(&tools).map_err(|_| error(SdkError::Config))?;
        let system = system
            .map(|text| vec![Message::system(text)])
            .unwrap_or_default();
        future_into_py(py, async move {
            let turn = session
                .send_tools_with_context(&text, &system, &tools, options)
                .await
                .map_err(error)?;
            serde_json::to_string(&turn).map_err(|_| error(SdkError::Model))
        })
    }
    #[pyo3(signature = (text, timeout_seconds=None, max_output_tokens=None, system=None))]
    fn send_json<'p>(
        &self,
        py: Python<'p>,
        text: String,
        timeout_seconds: Option<u64>,
        max_output_tokens: Option<u32>,
        system: Option<String>,
    ) -> PyResult<Bound<'p, PyAny>> {
        let session = self.0.clone();
        let options = options(timeout_seconds, max_output_tokens);
        let system = system
            .map(|text| vec![Message::system(text)])
            .unwrap_or_default();
        future_into_py(py, async move {
            let (value, usage) = session
                .send_json_with_context(&text, &system, options)
                .await
                .map_err(error)?;
            let mut payload = serde_json::Map::new();
            payload.insert("json".into(), value);
            payload.insert(
                "usage".into(),
                serde_json::to_value(usage).map_err(|_| error(SdkError::Model))?,
            );
            serde_json::to_string(&serde_json::Value::Object(payload))
                .map_err(|_| error(SdkError::Model))
        })
    }
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("SdkError", m.py().get_type::<SdkException>())?;
    m.add_function(wrap_pyfunction!(estimate_text_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(parse_json_object, m)?)?;
    m.add_function(wrap_pyfunction!(message_json, m)?)?;
    m.add_function(wrap_pyfunction!(connect, m)?)?;
    m.add_function(wrap_pyfunction!(run_loop, m)?)?;
    m.add_function(wrap_pyfunction!(turn_wire, m)?)?;
    Ok(())
}
