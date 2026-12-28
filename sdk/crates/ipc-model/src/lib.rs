//! Text and tool protocol providers.
use eventsource_stream::Eventsource;
use futures_util::StreamExt;
use ipc_types::{
    Message, RequestOptions, Result, Role, SdkError, TextResult, ToolCall, ToolDefinition, Usage,
};
use reqwest::{Client, Url, redirect::Policy};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Duration;

const MAX_RESPONSE_BYTES: usize = 4 * 1024 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Protocol {
    ChatCompletions,
    Responses,
    Anthropic,
    Mock,
}

#[derive(Clone)]
pub struct ModelConfig {
    pub protocol: Protocol,
    pub model: String,
    /// Full endpoint including protocol path, not a base URL.
    pub endpoint: String,
    pub api_key: String,
    /// Extra request headers a gateway needs (for example a session header).
    /// Restricted to non-hop-by-hop names.
    pub headers: Vec<(String, String)>,
    /// Optional reasoning effort level forwarded to the provider.
    pub reasoning_effort: Option<String>,
}
impl ModelConfig {
    pub fn mock() -> Self {
        Self {
            protocol: Protocol::Mock,
            model: "mock".into(),
            endpoint: String::new(),
            api_key: String::new(),
            headers: Vec::new(),
            reasoning_effort: None,
        }
    }
}

/// One streamed piece: answer text or provider reasoning.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StreamChunk {
    Text(String),
    Reasoning(String),
}

/// One provider turn: streamed text, the tool calls the host must run, and usage.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Turn {
    pub text: String,
    pub tool_calls: Vec<ToolCall>,
    pub usage: Usage,
    /// The provider stopped at its output ceiling; text/tool calls are partial
    /// and the host decides whether to continue or record a truncated turn.
    #[serde(default)]
    pub truncated: bool,
}
impl Turn {
    pub fn validate_text(&self) -> Result<()> {
        if self.truncated {
            return Err(SdkError::Truncated);
        }
        if self.text.trim().is_empty() {
            return Err(SdkError::Model);
        }
        Ok(())
    }

    pub fn validate_for_tools(&self) -> Result<()> {
        if self.truncated || self.tool_calls.is_empty() {
            self.validate_text()?;
        }
        Ok(())
    }

    pub fn into_text(self) -> TextResult {
        TextResult {
            text: self.text,
            usage: self.usage,
        }
    }
}

fn validate(options: RequestOptions) -> Result<RequestOptions> {
    if let Some(seconds) = options.timeout_seconds
        && !(1..=600).contains(&seconds)
    {
        return Err(SdkError::Config);
    }
    if let Some(tokens) = options.max_output_tokens
        && !(1..=65536).contains(&tokens)
    {
        return Err(SdkError::Config);
    }
    Ok(options)
}

/// System messages travel in each protocol's own slot, never as a user turn.
fn split_system(messages: &[Message]) -> (Vec<Message>, Vec<Message>) {
    let mut system = Vec::new();
    let mut rest = Vec::new();
    for message in messages {
        if message.role == Role::System {
            if !message.content.trim().is_empty() {
                system.push(message.clone());
            }
        } else {
            rest.push(message.clone());
        }
    }
    (system, rest)
}

fn system_prompt(system: &[Message]) -> String {
    system
        .iter()
        .map(|m| m.content.trim())
        .collect::<Vec<_>>()
        .join("\n\n")
}

fn role_name(role: Role) -> Result<&'static str> {
    match role {
        Role::System => Ok("system"),
        Role::User => Ok("user"),
        Role::Assistant => Ok("assistant"),
        Role::Tool => Err(SdkError::Config),
    }
}

/// Tool schemas use the shape each provider expects; the JSON Schema travels
/// as parameters (chat/responses) or input_schema (anthropic).
pub fn encode_tools(protocol: Protocol, tools: &[ToolDefinition]) -> Result<Value> {
    if tools.is_empty() {
        return Ok(Value::Null);
    }
    let encoded = tools
        .iter()
        .map(|tool| match protocol {
            Protocol::ChatCompletions => json!({
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
            }),
            Protocol::Responses => json!({
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
                "strict": false,
            }),
            Protocol::Anthropic => json!({
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.parameters,
            }),
            Protocol::Mock => Value::Null,
        })
        .collect::<Vec<_>>();
    if encoded.iter().any(Value::is_null) {
        return Err(SdkError::Config);
    }
    Ok(Value::Array(encoded))
}

fn arguments_text(call: &ToolCall) -> String {
    serde_json::to_string(&call.arguments).unwrap_or_else(|_| "{}".to_owned())
}

/// Render transcript entries on the wire. Assistant tool calls and tool results
/// take their protocol-specific forms; text keeps the historical shape.
pub fn encode_messages(protocol: Protocol, messages: &[Message]) -> Result<Vec<Value>> {
    if protocol == Protocol::Mock {
        return Err(SdkError::Config);
    }
    let mut out = Vec::new();
    for message in messages {
        match protocol {
            Protocol::ChatCompletions => {
                if message.role == Role::Tool {
                    let id = message.tool_call_id.as_deref().ok_or(SdkError::Config)?;
                    out.push(
                        json!({"role": "tool", "tool_call_id": id, "content": message.content}),
                    );
                } else if message.role == Role::Assistant && message.has_tool_calls() {
                    let calls = message
                        .tool_calls
                        .iter()
                        .map(|call| {
                            json!({
                                "id": call.id,
                                "type": "function",
                                "function": {"name": call.name, "arguments": arguments_text(call)},
                            })
                        })
                        .collect::<Vec<_>>();
                    let content = if message.content.is_empty() {
                        Value::Null
                    } else {
                        json!(message.content)
                    };
                    out.push(json!({"role": "assistant", "content": content, "tool_calls": calls}));
                } else {
                    out.push(json!({"role": role_name(message.role)?, "content": message.content}));
                }
            }
            Protocol::Responses => match message.role {
                Role::Tool => {
                    let id = message.tool_call_id.as_deref().ok_or(SdkError::Config)?;
                    out.push(json!({
                        "type": "function_call_output",
                        "call_id": id,
                        "output": message.content,
                    }));
                }
                Role::Assistant if message.has_tool_calls() => {
                    if !message.content.is_empty() {
                        out.push(json!({"role": "assistant", "content": message.content}));
                    }
                    for call in &message.tool_calls {
                        out.push(json!({
                            "type": "function_call",
                            "call_id": call.id,
                            "name": call.name,
                            "arguments": arguments_text(call),
                        }));
                    }
                }
                _ => {
                    out.push(json!({"role": role_name(message.role)?, "content": message.content}))
                }
            },
            Protocol::Anthropic => match message.role {
                Role::Tool => {
                    let id = message.tool_call_id.as_deref().ok_or(SdkError::Config)?;
                    let block = json!({
                        "type": "tool_result",
                        "tool_use_id": id,
                        "content": message.content,
                    });
                    // merge parallel tool results into one user message
                    if let Some(last) = out.last_mut() {
                        let is_tool_results = last["role"] == "user"
                            && last["content"]
                                .as_array()
                                .is_some_and(|blocks| blocks.iter().all(|b| b["type"] == "tool_result"));
                        if is_tool_results {
                            if let Some(blocks) = last["content"].as_array_mut() {
                                blocks.push(block);
                                continue;
                            }
                        }
                    }
                    out.push(json!({"role": "user", "content": [block]}));
                }
                Role::Assistant if message.has_tool_calls() => {
                    let mut blocks = Vec::new();
                    if !message.content.is_empty() {
                        blocks.push(json!({"type": "text", "text": message.content}));
                    }
                    for call in &message.tool_calls {
                        blocks.push(json!({
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": call.arguments,
                        }));
                    }
                    out.push(json!({"role": "assistant", "content": blocks}));
                }
                _ => {
                    out.push(json!({"role": role_name(message.role)?, "content": message.content}))
                }
            },
            Protocol::Mock => return Err(SdkError::Config),
        }
    }
    Ok(out)
}

#[derive(Clone)]
pub struct Model {
    config: ModelConfig,
    http: Client,
}
impl Model {
    pub fn protocol(&self) -> Protocol {
        self.config.protocol
    }

    pub fn new(config: ModelConfig) -> Result<Self> {
        if config.protocol != Protocol::Mock {
            let url = Url::parse(&config.endpoint).map_err(|_| SdkError::Config)?;
            let local = url.scheme() == "http"
                && matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"));
            if (!local && url.scheme() != "https")
                || !url.username().is_empty()
                || url.password().is_some()
                || config.model.trim().is_empty()
                || config.api_key.trim().is_empty()
            {
                return Err(SdkError::Config);
            }
        }
        let http = Client::builder()
            .redirect(Policy::none())
            .timeout(Duration::from_secs(120))
            .build()
            .map_err(|_| SdkError::Config)?;
        Ok(Self { config, http })
    }

    /// Plain text turn. Tool parts in the transcript are rejected here so a
    /// caller cannot silently drop tool results.
    pub async fn text(
        &self,
        messages: &[Message],
        options: RequestOptions,
        emit: impl FnMut(String) -> Result<()>,
    ) -> Result<TextResult> {
        if messages
            .iter()
            .any(|m| m.role == Role::Tool || m.has_tool_calls())
        {
            return Err(SdkError::Config);
        }
        let mut emit = emit;
        let turn = self
            .turn(messages, &[], options, |chunk| match chunk {
                StreamChunk::Text(text) => emit(text),
                StreamChunk::Reasoning(_) => Ok(()),
            })
            .await?;
        if !turn.tool_calls.is_empty() {
            return Err(SdkError::Model);
        }
        turn.validate_text()?;
        Ok(turn.into_text())
    }

    /// Full turn with optional tool definitions. Tool calls come back in the
    /// order the provider declared them.
    pub async fn turn(
        &self,
        messages: &[Message],
        tools: &[ToolDefinition],
        options: RequestOptions,
        mut emit: impl FnMut(StreamChunk) -> Result<()>,
    ) -> Result<Turn> {
        let options = validate(options)?;
        let protocol = self.config.protocol;
        if protocol == Protocol::Mock {
            let text = messages
                .iter()
                .rev()
                .find(|m| m.role == Role::User)
                .ok_or(SdkError::Config)?
                .content
                .clone();
            emit(StreamChunk::Text(text.clone()))?;
            return Ok(Turn {
                text,
                tool_calls: Vec::new(),
                usage: Usage::default(),
                truncated: false,
            });
        }
        let (system, rest) = split_system(messages);
        if rest.iter().all(|m| m.role != Role::User) {
            return Err(SdkError::Config);
        }
        let wire = encode_messages(protocol, &rest)?;
        let mut req = self
            .http
            .post(&self.config.endpoint)
            .header("Accept", "text/event-stream");
        if let Some(seconds) = options.timeout_seconds {
            req = req.timeout(Duration::from_secs(seconds));
        }
        req = if protocol == Protocol::Anthropic {
            req.header("x-api-key", &self.config.api_key)
                .header("anthropic-version", "2023-06-01")
        } else {
            req.bearer_auth(&self.config.api_key)
        };
        for (name, value) in &self.config.headers {
            let lowered = name.to_ascii_lowercase();
            if matches!(
                lowered.as_str(),
                "host" | "content-length" | "authorization" | "connection" | "transfer-encoding"
            ) || name.trim().is_empty()
            {
                continue;
            }
            req = req.header(name.as_str(), value.as_str());
        }
        let ceiling = options.max_output_tokens;
        let mut payload = match protocol {
            Protocol::ChatCompletions => {
                let mut body = json!({"model": self.config.model, "messages": wire, "stream": true, "stream_options": {"include_usage": true}});
                if !system.is_empty() {
                    let mut merged =
                        vec![json!({"role": "system", "content": system_prompt(&system)})];
                    merged.extend(wire.clone());
                    body["messages"] = Value::Array(merged);
                }
                if let Some(tokens) = ceiling {
                    body["max_tokens"] = json!(tokens);
                }
                if let Some(effort) = self.config.reasoning_effort.as_deref() {
                    body["reasoning_effort"] = json!(effort);
                }
                body
            }
            Protocol::Responses => {
                let mut body = json!({"model": self.config.model, "input": wire, "store": false, "stream": true});
                if !system.is_empty() {
                    body["instructions"] = json!(system_prompt(&system));
                }
                if let Some(tokens) = ceiling {
                    body["max_output_tokens"] = json!(tokens);
                }
                if let Some(effort) = self.config.reasoning_effort.as_deref() {
                    body["reasoning"] = json!({"effort": effort});
                }
                body
            }
            Protocol::Anthropic => {
                let mut body = json!({"model": self.config.model, "messages": wire, "max_tokens": ceiling.unwrap_or(4096), "stream": true});
                if !system.is_empty() {
                    body["system"] = json!(system_prompt(&system));
                }
                if let Some(effort) = self.config.reasoning_effort.as_deref() {
                    body["output_config"] = json!({"effort": effort});
                }
                body
            }
            Protocol::Mock => return Err(SdkError::Config),
        };
        if !tools.is_empty() {
            payload["tools"] = encode_tools(protocol, tools)?;
        }
        let response = req
            .json(&payload)
            .send()
            .await
            .map_err(|_| SdkError::Model)?;
        if !response.status().is_success() {
            return Err(SdkError::Http(response.status().as_u16()));
        }
        let mut events = response.bytes_stream().eventsource();
        let mut state = Decoder::default();
        while let Some(event) = events.next().await {
            let data = event.map_err(|_| SdkError::Model)?.data;
            if let Some(chunk) = state.accept(protocol, &data)? {
                emit(chunk)?;
            }
            if let Some(chunk) = state.queued_text.take() {
                emit(chunk)?;
            }
            if state.done {
                break;
            }
        }
        state.finish()
    }
}

/// Extract the first balanced JSON object. Providers wrap JSON in code fences
/// or a sentence of prose often enough that rejecting it outright wastes a turn.
pub fn parse_json_object(text: &str) -> Result<Value> {
    if text.len() > MAX_RESPONSE_BYTES {
        return Err(SdkError::Model);
    }
    let mut body = text.trim();
    if let Some(stripped) = body.strip_prefix("```") {
        let after_language = stripped.find('\n').map(|at| &stripped[at + 1..]);
        body = after_language.unwrap_or(stripped);
        if let Some(end) = body.rfind("```") {
            body = &body[..end];
        }
    }
    if let Ok(value) = serde_json::from_str::<Value>(body) {
        return if value.is_object() {
            Ok(value)
        } else {
            Err(SdkError::Model)
        };
    }
    let start = body.find('{').ok_or(SdkError::Model)?;
    let mut depth = 0i32;
    let mut in_string = false;
    let mut escaped = false;
    for (offset, c) in body[start..].char_indices() {
        if in_string {
            match c {
                '\\' if !escaped => escaped = true,
                '"' if !escaped => in_string = false,
                _ => escaped = false,
            }
            continue;
        }
        match c {
            '"' => in_string = true,
            '{' => depth += 1,
            '}' => {
                depth -= 1;
                if depth == 0 {
                    let candidate = &body[start..start + offset + c.len_utf8()];
                    let value: Value =
                        serde_json::from_str(candidate).map_err(|_| SdkError::Model)?;
                    return if value.is_object() {
                        Ok(value)
                    } else {
                        Err(SdkError::Model)
                    };
                }
            }
            _ => {}
        }
    }
    Err(SdkError::Model)
}

#[derive(Default)]
struct PartialCall {
    id: String,
    name: String,
    arguments: String,
}

#[derive(Default)]
struct Decoder {
    text: String,
    reasoning: String,
    usage: Usage,
    done: bool,
    truncated: bool,
    queued_text: Option<StreamChunk>,
    calls: BTreeMap<usize, PartialCall>,
    /// Anthropic content-block index to the call it streams into.
    blocks: BTreeMap<usize, usize>,
}

impl Decoder {
    fn push_delta(&mut self, chunk: &str) -> Result<Option<StreamChunk>> {
        if self.text.len() + chunk.len() > MAX_RESPONSE_BYTES || chunk.contains('\0') {
            return Err(SdkError::Model);
        }
        self.text.push_str(chunk);
        Ok(Some(StreamChunk::Text(chunk.to_owned())))
    }

    fn push_reasoning(&mut self, chunk: &str) -> Result<Option<StreamChunk>> {
        if self.reasoning.len() + chunk.len() > MAX_RESPONSE_BYTES || chunk.contains('\0') {
            return Err(SdkError::Model);
        }
        self.reasoning.push_str(chunk);
        Ok(Some(StreamChunk::Reasoning(chunk.to_owned())))
    }

    fn upsert_call(&mut self, id: String, name: &str, arguments: Option<&str>) {
        let existing = self
            .calls
            .iter()
            .find(|(_, call)| call.id == id)
            .map(|(slot, _)| *slot);
        let slot = match existing {
            Some(slot) => slot,
            None => {
                let slot = self.calls.len();
                self.calls.insert(slot, PartialCall::default());
                slot
            }
        };
        let entry = self.calls.entry(slot).or_default();
        entry.id = id;
        if !name.is_empty() {
            entry.name = name.to_owned();
        }
        if let Some(args) = arguments.filter(|value| !value.is_empty()) {
            entry.arguments = args.to_owned();
        }
    }

    fn accept(&mut self, protocol: Protocol, data: &str) -> Result<Option<StreamChunk>> {
        if protocol == Protocol::ChatCompletions && data.trim() == "[DONE]" {
            self.done = true;
            return Ok(None);
        }
        let v: Value = serde_json::from_str(data).map_err(|_| SdkError::Model)?;
        let kind = v["type"].as_str().unwrap_or("");
        if v.get("error").is_some_and(|e| !e.is_null())
            || matches!(kind, "error" | "response.failed")
        {
            return Err(SdkError::Model);
        }
        match protocol {
            Protocol::ChatCompletions => {
                if let Some(calls) = v
                    .pointer("/choices/0/delta/tool_calls")
                    .and_then(Value::as_array)
                {
                    for call in calls {
                        let index = call["index"].as_u64().unwrap_or(0) as usize;
                        let entry = self.calls.entry(index).or_default();
                        if let Some(id) = call["id"].as_str().filter(|s| !s.is_empty()) {
                            entry.id = id.to_owned();
                        }
                        if let Some(name) = call.pointer("/function/name").and_then(Value::as_str) {
                            entry.name.push_str(name);
                        }
                        if let Some(args) =
                            call.pointer("/function/arguments").and_then(Value::as_str)
                        {
                            entry.arguments.push_str(args);
                        }
                    }
                }
                match v["choices"][0]["finish_reason"].as_str() {
                    Some("stop" | "tool_calls") | None => {}
                    Some("length") => self.truncated = true,
                    Some(_) => return Err(SdkError::Model),
                }
                let reasoning = v["choices"][0]["delta"]["reasoning_content"]
                    .as_str()
                    .or(v["choices"][0]["delta"]["reasoning"].as_str())
                    .filter(|s| !s.is_empty());
                let chunk = v
                    .pointer("/choices/0/delta/content")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty());
                self.read_usage(&v["usage"]);
                if let Some(note) = reasoning {
                    if let Some(text) = chunk {
                        self.queued_text = self.push_delta(text)?;
                    }
                    return self.push_reasoning(note);
                }
                match chunk {
                    Some(text) => self.push_delta(text),
                    None => Ok(None),
                }
            }
            Protocol::Responses => {
                self.done = matches!(kind, "response.completed" | "response.incomplete");
                if kind == "response.incomplete" {
                    self.truncated = true;
                }
                if kind == "response.reasoning_summary_text.delta" {
                    let chunk = v["delta"].as_str().filter(|s| !s.is_empty());
                    return match chunk {
                        Some(text) => self.push_reasoning(text),
                        None => Ok(None),
                    };
                }
                match kind {
                    "response.output_item.added" | "response.output_item.done" => {
                        if v["item"]["type"] == "function_call" {
                            let id = v["item"]["call_id"]
                                .as_str()
                                .or(v["item"]["id"].as_str())
                                .ok_or(SdkError::Model)?
                                .to_owned();
                            self.upsert_call(
                                id,
                                v["item"]["name"].as_str().unwrap_or_default(),
                                v["item"]["arguments"].as_str(),
                            );
                        }
                    }
                    "response.completed" => {
                        if let Some(items) = v.pointer("/response/output").and_then(Value::as_array)
                        {
                            for item in items.iter().filter(|i| i["type"] == "function_call") {
                                let id = item["call_id"]
                                    .as_str()
                                    .or(item["id"].as_str())
                                    .ok_or(SdkError::Model)?
                                    .to_owned();
                                self.upsert_call(
                                    id,
                                    item["name"].as_str().unwrap_or_default(),
                                    item["arguments"].as_str(),
                                );
                            }
                        }
                    }
                    _ => {}
                }
                let chunk = (kind == "response.output_text.delta")
                    .then(|| &v["delta"])
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty());
                self.read_usage(&v["response"]["usage"]);
                match chunk {
                    Some(text) => self.push_delta(text),
                    None => Ok(None),
                }
            }
            Protocol::Anthropic => {
                match kind {
                    "content_block_start" => {
                        if v["content_block"]["type"] == "tool_use" {
                            let index = v["index"].as_u64().unwrap_or(0) as usize;
                            let slot = self.calls.len();
                            let entry = self.calls.entry(slot).or_default();
                            entry.id = v["content_block"]["id"]
                                .as_str()
                                .ok_or(SdkError::Model)?
                                .to_owned();
                            entry.name = v["content_block"]["name"]
                                .as_str()
                                .ok_or(SdkError::Model)?
                                .to_owned();
                            self.blocks.insert(index, slot);
                            return Ok(None);
                        }
                    }
                    "content_block_delta" => {
                        let index = v["index"].as_u64().unwrap_or(0) as usize;
                        if let Some(slot) = self.blocks.get(&index).copied() {
                            if v["delta"]["type"] == "input_json_delta"
                                && let Some(partial) = v["delta"]["partial_json"].as_str()
                            {
                                self.calls
                                    .entry(slot)
                                    .or_default()
                                    .arguments
                                    .push_str(partial);
                            }
                            return Ok(None);
                        }
                    }
                    "message_stop" => self.done = true,
                    _ => {}
                }
                match v["delta"]["stop_reason"].as_str() {
                    Some("end_turn" | "tool_use" | "stop_sequence") | None => {}
                    Some("max_tokens") => self.truncated = true,
                    Some(_) => return Err(SdkError::Model),
                }
                if kind == "content_block_delta" && v["delta"]["type"] == "thinking_delta" {
                    let chunk = v["delta"]["thinking"].as_str().filter(|s| !s.is_empty());
                    return match chunk {
                        Some(text) => self.push_reasoning(text),
                        None => Ok(None),
                    };
                }
                let chunk = (kind == "content_block_delta" && v["delta"]["type"] == "text_delta")
                    .then(|| &v["delta"]["text"])
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty());
                if kind == "message_start" {
                    self.read_usage(&v["message"]["usage"]);
                } else {
                    self.read_usage(&v["usage"]);
                }
                match chunk {
                    Some(text) => self.push_delta(text),
                    None => Ok(None),
                }
            }
            Protocol::Mock => Err(SdkError::Config),
        }
    }

    fn read_usage(&mut self, usage: &Value) {
        self.usage.input_tokens = usage["input_tokens"]
            .as_u64()
            .or(usage["prompt_tokens"].as_u64())
            .or(self.usage.input_tokens);
        self.usage.output_tokens = usage["output_tokens"]
            .as_u64()
            .or(usage["completion_tokens"].as_u64())
            .or(self.usage.output_tokens);
    }

    fn finish(self) -> Result<Turn> {
        if !self.done {
            return Err(SdkError::Model);
        }
        if self.truncated {
            return Ok(Turn {
                text: self.text,
                tool_calls: Vec::new(),
                usage: self.usage,
                truncated: true,
            });
        }
        let mut tool_calls = Vec::with_capacity(self.calls.len());
        for (_, call) in self.calls {
            if call.id.trim().is_empty() || call.name.trim().is_empty() {
                return Err(SdkError::Model);
            }
            let arguments = if call.arguments.trim().is_empty() {
                json!({})
            } else {
                let value: Value =
                    serde_json::from_str(&call.arguments).map_err(|_| SdkError::Model)?;
                if !value.is_object() {
                    return Err(SdkError::Model);
                }
                value
            };
            tool_calls.push(ToolCall {
                id: call.id,
                name: call.name,
                arguments,
            });
        }
        if self.text.is_empty() && tool_calls.is_empty() {
            return Err(SdkError::Model);
        }
        Ok(Turn {
            text: self.text,
            tool_calls,
            usage: self.usage,
            truncated: self.truncated,
        })
    }
}

/// Decode provider wire messages back into transcript entries. This is the
/// inverse of [\`encode_messages\`] and lets an application that already stores
/// wire-format transcript events feed the SDK without rewriting its history.
pub fn decode_wire_messages(protocol: Protocol, wire: &[Value]) -> Result<Vec<Message>> {
    if protocol == Protocol::Mock {
        return Err(SdkError::Config);
    }
    let mut out = Vec::new();
    for item in wire {
        let object = item.as_object().ok_or(SdkError::Config)?;
        let required = |field: &str| {
            object
                .get(field)
                .and_then(Value::as_str)
                .filter(|value| !value.trim().is_empty())
                .ok_or(SdkError::Config)
        };
        match protocol {
            Protocol::ChatCompletions => {
                let role = match object.get("role").and_then(Value::as_str) {
                    Some("system") => Role::System,
                    Some("user") => Role::User,
                    Some("assistant") => Role::Assistant,
                    Some("tool") => Role::Tool,
                    _ => return Err(SdkError::Config),
                };
                let content = wire_text(object.get("content"))?;
                let mut calls = Vec::new();
                if let Some(items) = object.get("tool_calls").and_then(Value::as_array) {
                    for call in items {
                        calls.push(ToolCall {
                            id: call["id"].as_str().ok_or(SdkError::Config)?.to_owned(),
                            name: call
                                .pointer("/function/name")
                                .and_then(Value::as_str)
                                .ok_or(SdkError::Config)?
                                .to_owned(),
                            arguments: parse_arguments(call.pointer("/function/arguments"))?,
                        });
                    }
                }
                out.push(Message {
                    role,
                    content,
                    tool_calls: calls,
                    tool_call_id: object
                        .get("tool_call_id")
                        .and_then(Value::as_str)
                        .map(str::to_owned),
                });
            }
            Protocol::Responses => match object.get("type").and_then(Value::as_str) {
                Some("function_call") => out.push(Message {
                    role: Role::Assistant,
                    content: String::new(),
                    tool_calls: vec![ToolCall {
                        id: required("call_id")?.to_owned(),
                        name: required("name")?.to_owned(),
                        arguments: parse_arguments(object.get("arguments"))?,
                    }],
                    tool_call_id: None,
                }),
                Some("function_call_output") => out.push(Message::tool_result(
                    required("call_id")?,
                    wire_text(Some(
                        object
                            .get("output")
                            .filter(|v| !v.is_null())
                            .ok_or(SdkError::Config)?,
                    ))?,
                )),
                _ => {
                    let role = match object.get("role").and_then(Value::as_str) {
                        Some("system") => Role::System,
                        Some("user") => Role::User,
                        Some("assistant") => Role::Assistant,
                        _ => return Err(SdkError::Config),
                    };
                    out.push(Message::new(role, wire_text(object.get("content"))?));
                }
            },
            Protocol::Anthropic => {
                let role = match object.get("role").and_then(Value::as_str) {
                    Some("user") => Role::User,
                    Some("assistant") => Role::Assistant,
                    Some("system") => Role::System,
                    _ => return Err(SdkError::Config),
                };
                match object.get("content") {
                    Some(Value::String(text)) => out.push(Message::new(role, text.clone())),
                    Some(Value::Array(blocks)) => {
                        let mut text = String::new();
                        let mut calls = Vec::new();
                        for block in blocks {
                            match block["type"].as_str() {
                                Some("text") => {
                                    text.push_str(block["text"].as_str().unwrap_or_default());
                                }
                                Some("tool_use") => calls.push(ToolCall {
                                    id: block["id"].as_str().ok_or(SdkError::Config)?.to_owned(),
                                    name: block["name"]
                                        .as_str()
                                        .ok_or(SdkError::Config)?
                                        .to_owned(),
                                    arguments: block
                                        .get("input")
                                        .cloned()
                                        .filter(Value::is_object)
                                        .ok_or(SdkError::Config)?,
                                }),
                                Some("tool_result") => out.push(Message::tool_result(
                                    block["tool_use_id"].as_str().ok_or(SdkError::Config)?,
                                    wire_text(block.get("content"))?,
                                )),
                                _ => return Err(SdkError::Config),
                            }
                        }
                        if !text.is_empty() || !calls.is_empty() {
                            out.push(Message {
                                role,
                                content: text,
                                tool_calls: calls,
                                tool_call_id: None,
                            });
                        }
                    }
                    _ => return Err(SdkError::Config),
                }
            }
            Protocol::Mock => return Err(SdkError::Config),
        }
    }
    Ok(out)
}

fn parse_arguments(value: Option<&Value>) -> Result<Value> {
    match value {
        Some(Value::String(text)) if text.trim().is_empty() => Ok(json!({})),
        Some(Value::String(text)) => {
            let parsed: Value = serde_json::from_str(text).map_err(|_| SdkError::Model)?;
            if parsed.is_object() {
                Ok(parsed)
            } else {
                Err(SdkError::Model)
            }
        }
        Some(Value::Object(_)) => Ok(value.cloned().unwrap_or_else(|| json!({}))),
        Some(_) | None => Ok(json!({})),
    }
}

fn wire_text(value: Option<&Value>) -> Result<String> {
    match value {
        None | Some(Value::Null) => Ok(String::new()),
        Some(Value::String(text)) => Ok(text.clone()),
        Some(Value::Array(blocks)) => {
            let mut text = String::new();
            for block in blocks {
                match block["type"].as_str() {
                    Some("text" | "input_text" | "output_text") => {
                        text.push_str(block["text"].as_str().ok_or(SdkError::Config)?);
                    }
                    _ => return Err(SdkError::Config),
                }
            }
            Ok(text)
        }
        Some(_) => Err(SdkError::Config),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn decoder_for(protocol: Protocol, frames: &[Value]) -> Decoder {
        let mut decoder = Decoder::default();
        for frame in frames {
            decoder.accept(protocol, &frame.to_string()).unwrap();
        }
        decoder
    }

    fn tool(name: &str) -> ToolDefinition {
        ToolDefinition::new(
            name,
            "run a command",
            json!({"type": "object", "properties": {"cmd": {"type": "string"}}}),
        )
    }

    #[test]
    fn tool_schemas_match_each_protocol() {
        let tools = [tool("bash")];
        let chat = encode_tools(Protocol::ChatCompletions, &tools).unwrap();
        assert_eq!(chat[0]["function"]["name"], "bash");
        assert_eq!(chat[0]["type"], "function");
        let responses = encode_tools(Protocol::Responses, &tools).unwrap();
        assert_eq!(responses[0]["name"], "bash");
        assert_eq!(responses[0]["strict"], false);
        let anthropic = encode_tools(Protocol::Anthropic, &tools).unwrap();
        assert_eq!(anthropic[0]["input_schema"]["type"], "object");
        assert!(encode_tools(Protocol::Mock, &tools).is_err());
        assert!(
            encode_tools(Protocol::ChatCompletions, &[])
                .unwrap()
                .is_null()
        );
    }

    #[test]
    fn tool_messages_take_the_protocol_shape() {
        let mut assistant = Message::assistant("");
        assistant.tool_calls.push(ToolCall {
            id: "c1".into(),
            name: "bash".into(),
            arguments: json!({"cmd": "id"}),
        });
        let result = Message::tool_result("c1", "uid=0");
        let messages = [Message::user("go"), assistant, result];

        let chat = encode_messages(Protocol::ChatCompletions, &messages).unwrap();
        assert_eq!(
            chat[1]["tool_calls"][0]["function"]["arguments"],
            "{\"cmd\":\"id\"}"
        );
        assert_eq!(chat[2]["role"], "tool");
        assert_eq!(chat[2]["tool_call_id"], "c1");

        let responses = encode_messages(Protocol::Responses, &messages).unwrap();
        assert_eq!(responses[1]["type"], "function_call");
        assert_eq!(responses[2]["type"], "function_call_output");

        let anthropic = encode_messages(Protocol::Anthropic, &messages).unwrap();
        assert_eq!(anthropic[1]["content"][0]["type"], "tool_use");
        assert_eq!(anthropic[2]["content"][0]["type"], "tool_result");
    }

    #[test]
    fn anthropic_merges_parallel_tool_results() {
        let mut assistant = Message::assistant("");
        assistant.tool_calls.push(ToolCall {
            id: "c1".into(),
            name: "bash".into(),
            arguments: json!({"cmd": "id"}),
        });
        assistant.tool_calls.push(ToolCall {
            id: "c2".into(),
            name: "bash".into(),
            arguments: json!({"cmd": "pwd"}),
        });
        let messages = [
            Message::user("go"),
            assistant,
            Message::tool_result("c1", "a"),
            Message::tool_result("c2", "b"),
        ];
        let anthropic = encode_messages(Protocol::Anthropic, &messages).unwrap();
        assert_eq!(anthropic.len(), 3);
        let blocks = anthropic[2]["content"].as_array().unwrap();
        assert_eq!(blocks.len(), 2);
        assert_eq!(blocks[0]["tool_use_id"], "c1");
        assert_eq!(blocks[1]["tool_use_id"], "c2");
    }

    #[test]
    fn chat_stream_accumulates_tool_calls() {
        let frames = [
            json!({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "bash", "arguments": "{\"cmd\":"}}]}}]}),
            json!({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"id\"}"}}]}}]}),
            json!({"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 3}}),
        ];
        let mut decoder = decoder_for(Protocol::ChatCompletions, &frames);
        decoder.accept(Protocol::ChatCompletions, "[DONE]").unwrap();
        let turn = decoder.finish().unwrap();
        assert_eq!(turn.tool_calls.len(), 1);
        assert_eq!(turn.tool_calls[0].id, "c1");
        assert_eq!(turn.tool_calls[0].arguments["cmd"], "id");
        assert_eq!(turn.usage.input_tokens, Some(3));
    }

    #[test]
    fn anthropic_stream_accumulates_tool_use() {
        let frames = [
            json!({"type": "message_start", "message": {"usage": {"input_tokens": 4}}}),
            json!({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "bash"}}),
            json!({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"cmd\": \"id\"}"}}),
            json!({"type": "message_stop"}),
        ];
        let turn = decoder_for(Protocol::Anthropic, &frames).finish().unwrap();
        assert_eq!(turn.tool_calls[0].id, "toolu_1");
        assert_eq!(turn.tool_calls[0].arguments["cmd"], "id");
    }

    #[test]
    fn responses_stream_reads_function_call_items() {
        let frames = [
            json!({"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call_9", "name": "bash", "arguments": "{\"cmd\": \"id\"}"}}),
            json!({"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 1}}}),
        ];
        let turn = decoder_for(Protocol::Responses, &frames).finish().unwrap();
        assert_eq!(turn.tool_calls[0].id, "call_9");
        assert_eq!(turn.tool_calls[0].name, "bash");
    }

    #[test]
    fn responses_stream_dedupes_a_tool_call_across_added_done_and_completed() {
        let frames = [
            json!({"type": "response.output_item.added", "item": {"type": "function_call", "call_id": "call_7", "name": "bash", "arguments": ""}}),
            json!({"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call_7", "name": "bash", "arguments": "{\"command\": \"id\"}"}}),
            json!({"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 1}, "output": [{"type": "function_call", "call_id": "call_7", "name": "bash", "arguments": "{\"command\": \"id\"}"}]}}),
        ];
        let turn = decoder_for(Protocol::Responses, &frames).finish().unwrap();
        assert_eq!(turn.tool_calls.len(), 1);
        assert_eq!(turn.tool_calls[0].id, "call_7");
        assert_eq!(turn.tool_calls[0].arguments["command"], "id");
    }

    #[test]
    fn broken_or_empty_turns_are_rejected() {
        let mut decoder = Decoder::default();
        decoder
            .accept(
                Protocol::ChatCompletions,
                &json!({"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]})
                    .to_string(),
            )
            .unwrap();
        assert!(decoder.finish().is_err(), "chat needs the done marker");
        let mut empty = Decoder::default();
        empty.accept(Protocol::ChatCompletions, "[DONE]").unwrap();
        assert!(empty.finish().is_err(), "an empty turn is not a result");
        let mut bad_arguments = Decoder::default();
        bad_arguments
            .accept(
                Protocol::ChatCompletions,
                &json!({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c", "function": {"name": "bash", "arguments": "[]"}}]}}]}).to_string(),
            )
            .unwrap();
        bad_arguments
            .accept(Protocol::ChatCompletions, "[DONE]")
            .unwrap();
        assert!(
            bad_arguments.finish().is_err(),
            "arguments must be an object"
        );
    }

    #[test]
    fn wire_messages_round_trip_through_the_decoder() {
        let mut assistant = Message::assistant("");
        assistant.tool_calls.push(ToolCall {
            id: "c1".into(),
            name: "bash".into(),
            arguments: json!({"cmd": "id"}),
        });
        let messages = [
            Message::user("go"),
            assistant,
            Message::tool_result("c1", "uid=0"),
            Message::assistant("done"),
        ];
        for protocol in [
            Protocol::ChatCompletions,
            Protocol::Responses,
            Protocol::Anthropic,
        ] {
            let wire = encode_messages(protocol, &messages).unwrap();
            let decoded = decode_wire_messages(protocol, &wire).unwrap();
            let again = encode_messages(protocol, &decoded).unwrap();
            assert_eq!(again, wire, "{protocol:?}");
        }
        assert!(
            decode_wire_messages(Protocol::ChatCompletions, &[json!({"role": "nope"})]).is_err()
        );
    }

    #[test]
    fn reasoning_and_truncation_are_reported() {
        let mut decoder = Decoder::default();
        let frame = json!({"choices": [{"delta": {"reasoning_content": "thinking..."}}]});
        match decoder
            .accept(Protocol::ChatCompletions, &frame.to_string())
            .unwrap()
        {
            Some(StreamChunk::Reasoning(text)) => assert_eq!(text, "thinking..."),
            other => panic!("expected reasoning, got {other:?}"),
        }
        let partial =
            json!({"choices": [{"delta": {"content": "half"}, "finish_reason": "length"}]});
        match decoder
            .accept(Protocol::ChatCompletions, &partial.to_string())
            .unwrap()
        {
            Some(StreamChunk::Text(text)) => assert_eq!(text, "half"),
            other => panic!("expected text, got {other:?}"),
        }
        decoder.accept(Protocol::ChatCompletions, "[DONE]").unwrap();
        let turn = decoder.finish().unwrap();
        assert!(turn.truncated);
        assert_eq!(turn.text, "half");

        let mut responses = Decoder::default();
        let incomplete =
            json!({"type": "response.incomplete", "response": {"usage": {"input_tokens": 1}}});
        responses
            .accept(Protocol::Responses, &incomplete.to_string())
            .unwrap();
        assert!(responses.finish().unwrap().truncated);
    }

    #[test]
    fn invalid_responses_items_are_config_errors() {
        for item in [
            json!({"type":"function_call","name":"echo"}),
            json!({"type":"function_call","call_id":"abc"}),
            json!({"type":"function_call_output","output":"ok"}),
            json!({"type":"function_call_output","call_id":"abc"}),
            json!({"type":"function_call_output","call_id":"abc","output":null}),
        ] {
            assert!(matches!(
                decode_wire_messages(Protocol::Responses, &[item]),
                Err(SdkError::Config)
            ));
        }
    }

    #[test]
    fn wire_text_blocks_preserve_text_or_reject_unsupported_content() {
        for (protocol, kind) in [
            (Protocol::ChatCompletions, "text"),
            (Protocol::Responses, "input_text"),
            (Protocol::Responses, "output_text"),
        ] {
            let wire = json!({"role":"user","content":[{"type":kind,"text":"a"},{"type":kind,"text":" b"}]});
            assert_eq!(
                decode_wire_messages(protocol, &[wire]).unwrap(),
                [Message::user("a b")]
            );
            for block in [json!({"type":"image"}), json!({"type":kind})] {
                let invalid = json!({"role":"user","content":[block]});
                assert!(matches!(
                    decode_wire_messages(protocol, &[invalid]),
                    Err(SdkError::Config)
                ));
            }
        }
    }

    #[test]
    fn request_options_are_validated() {
        assert!(validate(RequestOptions::default()).is_ok());
        assert!(
            validate(RequestOptions {
                timeout_seconds: Some(0),
                max_output_tokens: None
            })
            .is_err()
        );
        assert!(
            validate(RequestOptions {
                timeout_seconds: Some(601),
                max_output_tokens: None
            })
            .is_err()
        );
        assert!(
            validate(RequestOptions {
                timeout_seconds: None,
                max_output_tokens: Some(0)
            })
            .is_err()
        );
        assert!(
            validate(RequestOptions {
                timeout_seconds: Some(90),
                max_output_tokens: Some(2048)
            })
            .is_ok()
        );
    }

    #[test]
    fn system_messages_are_split_from_the_turn_list() {
        let messages = [
            Message::system("be careful"),
            Message::user("hi"),
            Message::system("  "),
            Message::assistant("hello"),
        ];
        let (system, rest) = split_system(&messages);
        assert_eq!(system.len(), 1);
        assert_eq!(rest.len(), 2);
        assert_eq!(system_prompt(&system), "be careful");
    }

    #[test]
    fn json_objects_survive_fences_and_prose() {
        assert_eq!(parse_json_object("{\"a\":1}").unwrap()["a"], 1);
        let fence: String = std::iter::repeat_n(char::from(96), 3).collect();
        let fenced = format!(
            "Sure:\n{0}json\n{{\"actions\":[]}}\n{1}\ndone",
            fence, fence
        );
        assert!(parse_json_object(&fenced).unwrap()["actions"].is_array());
        assert!(parse_json_object("no object here").is_err());
        assert!(parse_json_object("[1,2,3]").is_err());
        assert!(parse_json_object(r#"[{"a":1},{"a":2}]"#).is_err());
    }

    #[test]
    fn text_boundary_and_mixed_frames() {
        let mut decoder = Decoder::default();
        let frame = json!({"choices":[{"delta":{"reasoning":"note", "content":"answer"}}]});
        let part = decoder
            .accept(Protocol::ChatCompletions, &frame.to_string())
            .unwrap();
        assert!(matches!(part, Some(StreamChunk::Reasoning(_))));
        assert!(matches!(decoder.queued_text.take(), Some(StreamChunk::Text(x)) if x=="answer"));
        decoder.accept(Protocol::ChatCompletions, "[DONE]").unwrap();
        let mut turn = decoder.finish().unwrap();
        assert_eq!(turn.text, "answer");
        turn.truncated = true;
        assert!(matches!(turn.validate_text(), Err(SdkError::Truncated)));
        turn.truncated = false;
        turn.text = "  ".into();
        assert!(turn.validate_text().is_err());
    }
}
