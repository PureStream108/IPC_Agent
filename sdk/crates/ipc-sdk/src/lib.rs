use futures_util::future::join_all;
pub mod dispatch;
pub use ipc_context::{estimate_text_tokens, preview, project};
pub use ipc_model::Model;
pub use ipc_model::{
    ModelConfig, Protocol, StreamChunk, Turn, decode_wire_messages, encode_messages,
    parse_json_object,
};
use ipc_storage::Store;
pub use ipc_storage::{EngineLease, Seat, WorkItem};
pub use ipc_types::*;
use serde::{Deserialize, Serialize};
use std::future::Future;
use std::pin::Pin;
pub use uuid::Uuid;

/// Boxed executor future: the host runs one tool call.
pub type ToolFuture = Pin<Box<dyn Future<Output = Result<String>> + Send + 'static>>;

/// Host side of the tool loop. \`execute\` receives the exact arguments the model
/// produced. Returning \`Err\` aborts the run; a tool-level failure the model
/// should see belongs in the returned text.
pub trait ToolHandler: Send + Sync {
    fn execute(&self, call: ToolCall) -> ToolFuture;
}

/// Loop bounds. Defaults mirror the application: 16 steps, 4 parallel calls,
/// 8 identical batches before the run is rejected.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RunLimits {
    pub max_steps: usize,
    pub max_parallel_tools: usize,
    pub repeated_batch_limit: usize,
}
impl Default for RunLimits {
    fn default() -> Self {
        Self {
            max_steps: 16,
            max_parallel_tools: 4,
            repeated_batch_limit: 8,
        }
    }
}
impl RunLimits {
    pub fn validated(self) -> Result<Self> {
        if self.max_steps == 0
            || self.max_parallel_tools == 0
            || self.max_parallel_tools > 32
            || self.repeated_batch_limit == 0
        {
            return Err(SdkError::Config);
        }
        Ok(self)
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolRun {
    pub text: String,
    pub usage: Usage,
    pub steps: usize,
    pub calls: usize,
}

#[derive(Clone)]
pub struct Client {
    store: Store,
    model: Model,
    limit: usize,
    options: RequestOptions,
}

#[derive(Clone)]
pub struct Session {
    client: Client,
    id: Uuid,
}

impl Client {
    pub async fn connect(database_url: &str, config: ModelConfig, limit: usize) -> Result<Self> {
        Self::connect_with(database_url, config, limit, RequestOptions::default()).await
    }

    /// options are per-client defaults; a single call may override them.
    pub async fn connect_with(
        database_url: &str,
        config: ModelConfig,
        limit: usize,
        options: RequestOptions,
    ) -> Result<Self> {
        if limit == 0 {
            return Err(SdkError::Config);
        }
        let model = Model::new(config)?;
        Ok(Self {
            store: Store::connect(database_url).await?,
            model,
            limit,
            options,
        })
    }

    pub async fn create_session(&self) -> Result<Session> {
        Ok(Session {
            client: self.clone(),
            id: self.store.create().await?,
        })
    }

    pub async fn resume(&self, id: Uuid) -> Result<Session> {
        self.store.revision(id).await?;
        Ok(Session {
            client: self.clone(),
            id,
        })
    }

    pub fn options(&self) -> RequestOptions {
        self.options
    }

    /// Shadow projection of an application work item. The application stays the
    /// writer of record; this row is what a later phase reads instead.
    pub async fn shadow_work_item(&self, item: &WorkItem) -> Result<()> {
        self.store.shadow_work_item(item).await
    }

    pub async fn shadow_observation(
        &self,
        scope_id: &str,
        observation_id: &str,
        kind: &str,
        payload: &serde_json::Value,
    ) -> Result<()> {
        self.store
            .shadow_observation(scope_id, observation_id, kind, payload)
            .await
    }

    pub async fn shadow_judgment(
        &self,
        scope_id: &str,
        item_key: &str,
        verdict: &str,
        reason: &str,
    ) -> Result<()> {
        self.store
            .shadow_judgment(scope_id, item_key, verdict, reason)
            .await
    }

    pub async fn work_items(&self, scope_id: &str) -> Result<Vec<WorkItem>> {
        self.store.work_items(scope_id).await
    }

    /// Claim one work item with a lease token. False means somebody else holds it.
    pub async fn claim_work_item(
        &self,
        scope_id: &str,
        item_key: &str,
        member: &str,
        lease_owner: &str,
        lease_token: &str,
        seconds: i64,
    ) -> Result<bool> {
        self.store
            .claim_work_item(
                scope_id,
                item_key,
                member,
                lease_owner,
                lease_token,
                seconds,
            )
            .await
    }

    pub async fn heartbeat_work_item(
        &self,
        scope_id: &str,
        item_key: &str,
        lease_token: &str,
        seconds: i64,
    ) -> Result<bool> {
        self.store
            .heartbeat_work_item(scope_id, item_key, lease_token, seconds)
            .await
    }

    pub async fn release_work_item(
        &self,
        scope_id: &str,
        item_key: &str,
        lease_token: &str,
        status: &str,
    ) -> Result<bool> {
        self.store
            .release_work_item(scope_id, item_key, lease_token, status)
            .await
    }

    /// Reopen claims whose lease expired, the way a crashed host is reaped.
    pub async fn expire_work_items(&self, scope_id: &str) -> Result<u64> {
        self.store.expire_work_items(scope_id).await
    }

    /// Take the dispatch lease for a scope. Taking over an expired lease bumps
    /// the epoch, which fences the older holder.
    pub async fn acquire_engine_lease(
        &self,
        scope_id: &str,
        owner: &str,
        seconds: i64,
    ) -> Result<Option<EngineLease>> {
        self.store
            .acquire_engine_lease(scope_id, owner, seconds)
            .await
    }

    pub async fn renew_engine_lease(
        &self,
        scope_id: &str,
        owner: &str,
        epoch: i64,
        seconds: i64,
    ) -> Result<bool> {
        self.store
            .renew_engine_lease(scope_id, owner, epoch, seconds)
            .await
    }

    pub async fn release_engine_lease(
        &self,
        scope_id: &str,
        owner: &str,
        epoch: i64,
    ) -> Result<bool> {
        self.store
            .release_engine_lease(scope_id, owner, epoch)
            .await
    }

    /// Plan one tick from the shadow projection: which open items fit now,
    /// which wait, and which are skipped because they are already claimed.
    pub async fn plan_tick(
        &self,
        scope_id: &str,
        active: usize,
        capacity: usize,
    ) -> Result<dispatch::TickPlan> {
        let items = self.store.work_items(scope_id).await?;
        dispatch::plan_tick_for(&items, active, capacity)
    }

    /// Take a working seat. `session_ref` survives a later handoff.
    pub async fn claim_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        role: &str,
        owner: &str,
        session_ref: Option<&str>,
        seconds: i64,
    ) -> Result<Option<Seat>> {
        self.store
            .claim_seat(scope_id, seat_key, role, owner, session_ref, seconds)
            .await
    }

    pub async fn heartbeat_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        owner: &str,
        epoch: i64,
        seconds: i64,
    ) -> Result<bool> {
        self.store
            .heartbeat_seat(scope_id, seat_key, owner, epoch, seconds)
            .await
    }

    /// Replace the holder while keeping the conversation attached to the seat.
    pub async fn handoff_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        from_owner: &str,
        from_epoch: i64,
        to_owner: &str,
        seconds: i64,
    ) -> Result<Option<Seat>> {
        self.store
            .handoff_seat(
                scope_id, seat_key, from_owner, from_epoch, to_owner, seconds,
            )
            .await
    }

    pub async fn release_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        owner: &str,
        epoch: i64,
    ) -> Result<bool> {
        self.store
            .release_seat(scope_id, seat_key, owner, epoch)
            .await
    }

    pub async fn seats(&self, scope_id: &str) -> Result<Vec<Seat>> {
        self.store.seats(scope_id).await
    }

    pub async fn close(&self) {
        self.store.close().await;
    }
}

/// Group call indexes for execution. Adjacent parallel-safe calls share a group
/// up to \`max_parallel\`; every other call runs alone. Provider order is kept.
pub fn plan_groups(
    calls: &[ToolCall],
    tools: &[ToolDefinition],
    max_parallel: usize,
) -> Result<Vec<Vec<usize>>> {
    if max_parallel == 0 {
        return Err(SdkError::Config);
    }
    let mut groups: Vec<Vec<usize>> = Vec::new();
    let mut current: Vec<usize> = Vec::new();
    for (index, call) in calls.iter().enumerate() {
        let definition = tools
            .iter()
            .find(|tool| tool.name == call.name)
            .ok_or(SdkError::Config)?;
        if !definition.parallel_safe {
            if !current.is_empty() {
                groups.push(std::mem::take(&mut current));
            }
            groups.push(vec![index]);
            continue;
        }
        current.push(index);
        if current.len() >= max_parallel {
            groups.push(std::mem::take(&mut current));
        }
    }
    if !current.is_empty() {
        groups.push(current);
    }
    Ok(groups)
}

fn add_usage(total: &mut Usage, next: Usage) {
    total.input_tokens = match (total.input_tokens, next.input_tokens) {
        (Some(a), Some(b)) => Some(a.saturating_add(b)),
        (a, b) => a.or(b),
    };
    total.output_tokens = match (total.output_tokens, next.output_tokens) {
        (Some(a), Some(b)) => Some(a.saturating_add(b)),
        (a, b) => a.or(b),
    };
}

/// Outcome of one loop over a caller-provided transcript.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct LoopOutcome {
    pub text: String,
    pub usage: Usage,
    pub steps: usize,
    pub calls: usize,
    /// Messages produced by the loop (assistant turns and tool results) so the
    /// caller can persist them in its own event log.
    pub transcript: Vec<Message>,
}

/// Run the tool loop over a caller-provided transcript without touching the SDK
/// store: the embedding application stays the single writer of its own log.
/// Deltas and tool calls are streamed through `emit`.
pub async fn run_loop<H: ToolHandler>(
    model: &Model,
    request: Vec<Message>,
    tools: &[ToolDefinition],
    handler: &H,
    limits: RunLimits,
    options: RequestOptions,
    emit: impl FnMut(TextEvent) -> Result<()>,
) -> Result<LoopOutcome> {
    let mut emit = emit;
    let outcome = drive_loop(model, request, tools, handler, limits, options, &mut emit).await?;
    emit(TextEvent::Usage(outcome.usage))?;
    emit(TextEvent::Completed)?;
    Ok(outcome)
}

async fn drive_loop<H: ToolHandler>(
    model: &Model,
    mut request: Vec<Message>,
    tools: &[ToolDefinition],
    handler: &H,
    limits: RunLimits,
    options: RequestOptions,
    mut emit: impl FnMut(TextEvent) -> Result<()>,
) -> Result<LoopOutcome> {
    let limits = limits.validated()?;
    let mut transcript: Vec<Message> = Vec::new();
    let mut usage = Usage::default();
    let mut steps = 0usize;
    let mut calls_made = 0usize;
    let mut previous_batch: Option<Vec<(String, serde_json::Value)>> = None;
    let mut repeats = 0usize;
    let text = loop {
        if steps >= limits.max_steps {
            return Err(SdkError::Tool("tool loop step limit reached".to_owned()));
        }
        steps += 1;
        let mut turn = model
            .turn(&request, tools, options, |chunk| match chunk {
                StreamChunk::Text(text) => emit(TextEvent::Delta(text)),
                StreamChunk::Reasoning(text) => emit(TextEvent::Reasoning(text)),
            })
            .await?;
        turn.validate_for_tools()?;
        add_usage(&mut usage, turn.usage);
        if turn.tool_calls.is_empty() {
            transcript.push(Message {
                role: Role::Assistant,
                content: turn.text.clone(),
                tool_calls: Vec::new(),
                tool_call_id: None,
            });
            break turn.text;
        }
        let mut groups = plan_groups(&turn.tool_calls, tools, limits.max_parallel_tools)?;
        let terminal = groups.iter().position(|group| {
            group.iter().any(|&index| {
                tools
                    .iter()
                    .find(|tool| tool.name == turn.tool_calls[index].name)
                    .is_some_and(|tool| tool.terminal)
            })
        });
        if let Some(last) = terminal {
            groups.truncate(last + 1);
            turn.tool_calls.truncate(groups.iter().map(Vec::len).sum());
        }
        for call in &turn.tool_calls {
            emit(TextEvent::ToolCall(call.clone()))?;
        }
        let batch: Vec<(String, serde_json::Value)> = turn
            .tool_calls
            .iter()
            .map(|call| (call.name.clone(), call.arguments.clone()))
            .collect();
        if previous_batch.as_ref() == Some(&batch) {
            repeats += 1;
            if repeats >= limits.repeated_batch_limit {
                return Err(SdkError::Tool("repeated tool batch".to_owned()));
            }
        } else {
            repeats = 0;
            previous_batch = Some(batch);
        }
        let assistant = Message {
            role: Role::Assistant,
            content: turn.text.clone(),
            tool_calls: turn.tool_calls.clone(),
            tool_call_id: None,
        };
        transcript.push(assistant.clone());
        request.push(assistant);
        for group in groups {
            let futures = group
                .iter()
                .map(|index| handler.execute(turn.tool_calls[*index].clone()))
                .collect::<Vec<_>>();
            let results = join_all(futures).await;
            calls_made += group.len();
            for (slot, outcome) in group.iter().zip(results) {
                let output = outcome?;
                let message = Message::tool_result(turn.tool_calls[*slot].id.clone(), output);
                transcript.push(message.clone());
                request.push(message);
            }
        }
        if terminal.is_some() {
            break turn.text;
        }
    };
    Ok(LoopOutcome {
        text,
        usage,
        steps,
        calls: calls_made,
        transcript,
    })
}

/// One turn expressed in provider wire format, for hosts whose session log is
/// already wire-shaped: the SDK decodes the history, runs the turn, and returns
/// the assistant messages to persist.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WireTurn {
    pub text: String,
    pub usage: Usage,
    pub tool_calls: Vec<ToolCall>,
    pub truncated: bool,
    pub messages: Vec<serde_json::Value>,
}

pub async fn turn_wire(
    model: &Model,
    wire: Vec<serde_json::Value>,
    system: Option<String>,
    tools: Vec<ToolDefinition>,
    options: RequestOptions,
    emit: impl FnMut(StreamChunk) -> Result<()>,
) -> Result<WireTurn> {
    let protocol = model.protocol();
    let mut request = decode_wire_messages(protocol, &wire)?;
    if let Some(system) = system.filter(|text| !text.trim().is_empty()) {
        request.insert(0, Message::system(system));
    }
    let turn = model.turn(&request, &tools, options, emit).await?;
    let assistant = Message {
        role: Role::Assistant,
        content: turn.text.clone(),
        tool_calls: turn.tool_calls.clone(),
        tool_call_id: None,
    };
    let messages = encode_messages(protocol, &[assistant])?;
    Ok(WireTurn {
        text: turn.text,
        usage: turn.usage,
        tool_calls: turn.tool_calls,
        truncated: turn.truncated,
        messages,
    })
}

// Older terminal batches persisted unexecuted calls after a matching result prefix.
fn trim_unexecuted_suffixes(history: &mut [Message]) {
    for index in 0..history.len() {
        let (before, rest) = history.split_at_mut(index);
        let Some(assistant) = before.last_mut() else {
            continue;
        };
        if assistant.role != Role::Assistant || !assistant.has_tool_calls() {
            continue;
        }
        let n = rest.iter().take_while(|m| m.role == Role::Tool).count();
        if n > 0
            && n < assistant.tool_calls.len()
            && rest.get(n).is_none_or(|m| m.role == Role::User)
            && rest[..n]
                .iter()
                .zip(&assistant.tool_calls)
                .all(|(result, call)| result.tool_call_id.as_deref() == Some(&call.id))
        {
            assistant.tool_calls.truncate(n);
        }
    }
}

impl Session {
    fn resolve_options(&self, options: RequestOptions) -> RequestOptions {
        let defaults = self.client.options;
        RequestOptions {
            timeout_seconds: options.timeout_seconds.or(defaults.timeout_seconds),
            max_output_tokens: options.max_output_tokens.or(defaults.max_output_tokens),
        }
    }

    pub fn id(&self) -> Uuid {
        self.id
    }

    pub async fn history(&self, after: i64, limit: i64) -> Result<Vec<Message>> {
        self.client.store.history(self.id, after, limit).await
    }

    pub async fn send(&self, prompt: &str) -> Result<TextResult> {
        self.send_with(prompt, self.client.options).await
    }

    pub async fn send_with(&self, prompt: &str, options: RequestOptions) -> Result<TextResult> {
        self.stream_with(prompt, options, |_| Ok(())).await
    }

    /// One turn with request-scoped system instructions. They constrain this
    /// call only and are never persisted as transcript.
    pub async fn send_with_context(
        &self,
        prompt: &str,
        system: &[Message],
        options: RequestOptions,
    ) -> Result<TextResult> {
        self.stream_with_context(prompt, system, options, |_| Ok(()))
            .await
    }

    /// Only Completed confirms that the exchange has committed to PostgreSQL.
    pub async fn stream(
        &self,
        prompt: &str,
        emit: impl FnMut(TextEvent) -> Result<()>,
    ) -> Result<TextResult> {
        self.stream_with(prompt, self.client.options, emit).await
    }

    pub async fn stream_with(
        &self,
        prompt: &str,
        options: RequestOptions,
        emit: impl FnMut(TextEvent) -> Result<()>,
    ) -> Result<TextResult> {
        self.stream_with_context(prompt, &[], options, emit).await
    }

    pub async fn stream_with_context(
        &self,
        prompt: &str,
        system: &[Message],
        options: RequestOptions,
        emit: impl FnMut(TextEvent) -> Result<()>,
    ) -> Result<TextResult> {
        let (revision, request) = self.prepare(prompt, system).await?;
        let mut emit = emit;
        let turn = self
            .client
            .model
            .turn(
                &request,
                &[],
                self.resolve_options(options),
                |chunk| match chunk {
                    StreamChunk::Text(text) => emit(TextEvent::Delta(text)),
                    StreamChunk::Reasoning(text) => emit(TextEvent::Reasoning(text)),
                },
            )
            .await?;
        turn.validate_for_tools()?;
        if !turn.tool_calls.is_empty() {
            return Err(SdkError::Config);
        }
        self.commit(revision, prompt, &turn.text, turn.usage, &[])
            .await?;
        emit(TextEvent::Usage(turn.usage))?;
        emit(TextEvent::Completed)?;
        Ok(turn.into_text())
    }

    /// One turn whose reply must be a JSON object. The raw text is what gets
    /// persisted, so history stays a faithful transcript.
    pub async fn send_json(&self, prompt: &str) -> Result<(serde_json::Value, Usage)> {
        self.send_json_with_context(prompt, &[], self.client.options)
            .await
    }

    pub async fn send_json_with_context(
        &self,
        prompt: &str,
        system: &[Message],
        options: RequestOptions,
    ) -> Result<(serde_json::Value, Usage)> {
        let result = self.send_with_context(prompt, system, options).await?;
        let value = parse_json_object(&result.text)?;
        Ok((value, result.usage))
    }

    /// A single tool turn. Not committed: the caller owns the loop, so it must
    /// store the turn together with its results (see \`run_tools\`).
    pub async fn send_tools(
        &self,
        prompt: &str,
        tools: &[ToolDefinition],
        options: RequestOptions,
    ) -> Result<Turn> {
        self.stream_tools(prompt, tools, options, |_| Ok(())).await
    }

    pub async fn send_tools_with_context(
        &self,
        prompt: &str,
        system: &[Message],
        tools: &[ToolDefinition],
        options: RequestOptions,
    ) -> Result<Turn> {
        self.stream_tools_with_context(prompt, system, tools, options, |_| Ok(()))
            .await
    }

    pub async fn stream_tools(
        &self,
        prompt: &str,
        tools: &[ToolDefinition],
        options: RequestOptions,
        emit: impl FnMut(TextEvent) -> Result<()>,
    ) -> Result<Turn> {
        self.stream_tools_with_context(prompt, &[], tools, options, emit)
            .await
    }

    pub async fn stream_tools_with_context(
        &self,
        prompt: &str,
        system: &[Message],
        tools: &[ToolDefinition],
        options: RequestOptions,
        emit: impl FnMut(TextEvent) -> Result<()>,
    ) -> Result<Turn> {
        let (_, request) = self.prepare(prompt, system).await?;
        let mut emit = emit;
        let turn = self
            .client
            .model
            .turn(
                &request,
                tools,
                self.resolve_options(options),
                |chunk| match chunk {
                    StreamChunk::Text(text) => emit(TextEvent::Delta(text)),
                    StreamChunk::Reasoning(text) => emit(TextEvent::Reasoning(text)),
                },
            )
            .await?;
        turn.validate_for_tools()?;
        for call in &turn.tool_calls {
            emit(TextEvent::ToolCall(call.clone()))?;
        }
        emit(TextEvent::Usage(turn.usage))?;
        emit(TextEvent::Completed)?;
        Ok(turn)
    }

    /// Drive the whole tool loop and commit one structured exchange.
    pub async fn run_tools<H: ToolHandler>(
        &self,
        prompt: &str,
        tools: &[ToolDefinition],
        handler: &H,
        limits: RunLimits,
        options: RequestOptions,
        emit: impl FnMut(TextEvent) -> Result<()>,
    ) -> Result<ToolRun> {
        self.run_tools_with_context(prompt, &[], tools, handler, limits, options, emit)
            .await
    }

    #[expect(clippy::too_many_arguments, reason = "preserve the public session API")]
    pub async fn run_tools_with_context<H: ToolHandler>(
        &self,
        prompt: &str,
        system: &[Message],
        tools: &[ToolDefinition],
        handler: &H,
        limits: RunLimits,
        options: RequestOptions,
        emit: impl FnMut(TextEvent) -> Result<()>,
    ) -> Result<ToolRun> {
        let (revision, request) = self.prepare(prompt, system).await?;
        let mut emit = emit;
        let outcome = drive_loop(
            &self.client.model,
            request,
            tools,
            handler,
            limits,
            self.resolve_options(options),
            &mut emit,
        )
        .await?;
        let result = TextResult {
            text: outcome.text.clone(),
            usage: outcome.usage,
        };
        self.client
            .store
            .append(self.id, revision, prompt, &result, &outcome.transcript)
            .await?;
        emit(TextEvent::Usage(outcome.usage))?;
        emit(TextEvent::Completed)?;
        Ok(ToolRun {
            text: outcome.text,
            usage: outcome.usage,
            steps: outcome.steps,
            calls: outcome.calls,
        })
    }

    async fn prepare(&self, prompt: &str, system: &[Message]) -> Result<(i64, Vec<Message>)> {
        if system.iter().any(|m| m.role != Role::System) {
            return Err(SdkError::Config);
        }
        let revision = self.client.store.revision(self.id).await?;
        let mut history = self.history((revision - 200).max(0), 200).await?;
        trim_unexecuted_suffixes(&mut history);
        let mut input = system.to_vec();
        // Ignore malformed historical text pairs in projection only, never in history().
        let mut pairs = history.into_iter().peekable();
        while let Some(message) = pairs.next() {
            if message.role == Role::User
                && pairs.peek().is_some_and(|next| {
                    next.role == Role::Assistant
                        && next.content.trim().is_empty()
                        && !next.has_tool_calls()
                })
            {
                pairs.next();
                continue;
            }
            input.push(message);
        }
        Ok((revision, project(&input, prompt, self.client.limit)?))
    }

    async fn commit(
        &self,
        revision: i64,
        prompt: &str,
        reply: &str,
        usage: Usage,
        transcript: &[Message],
    ) -> Result<()> {
        let result = TextResult {
            text: reply.to_owned(),
            usage,
        };
        self.client
            .store
            .append(self.id, revision, prompt, &result, transcript)
            .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn call(name: &str) -> ToolCall {
        ToolCall {
            id: format!("id-{name}"),
            name: name.into(),
            arguments: json!({}),
        }
    }

    fn definition(name: &str, parallel_safe: bool, terminal: bool) -> ToolDefinition {
        ToolDefinition::new(name, "", json!({"type": "object"}))
            .parallel(parallel_safe)
            .terminal(terminal)
    }

    #[test]
    fn legacy_terminal_projection_trims_only_unexecuted_suffixes() {
        let mut assistant = Message::assistant("");
        assistant.tool_calls = vec![call("done"), call("later")];
        let mut history = vec![
            Message::user("first"),
            assistant.clone(),
            Message::tool_result("id-done", "ok"),
            Message::user("second"),
            Message::assistant("ok"),
        ];
        trim_unexecuted_suffixes(&mut history);
        assert_eq!(history[1].tool_calls, vec![call("done")]);
        assert!(project(&history, "next", 512).is_ok());
        history[1] = assistant;
        history[2] = Message::tool_result("unknown", "bad");
        trim_unexecuted_suffixes(&mut history);
        assert!(project(&history, "next", 512).is_err());
    }

    #[test]
    fn adjacent_parallel_calls_share_a_group() {
        let tools = [
            definition("bash", false, false),
            definition("read", true, false),
            definition("grep", true, false),
        ];
        let calls = [call("read"), call("grep"), call("bash"), call("grep")];
        let groups = plan_groups(&calls, &tools, 4).unwrap();
        assert_eq!(groups, vec![vec![0, 1], vec![2], vec![3]]);
        let capped = plan_groups(&[call("read"), call("grep")], &tools, 1).unwrap();
        assert_eq!(capped, vec![vec![0], vec![1]]);
        assert!(plan_groups(&[call("missing")], &tools, 4).is_err());
        assert!(plan_groups(&calls, &tools, 0).is_err());
    }

    #[test]
    fn serial_calls_never_share_a_group() {
        let tools = [definition("bash", false, false)];
        let groups = plan_groups(&[call("bash"), call("bash")], &tools, 4).unwrap();
        assert_eq!(groups, vec![vec![0], vec![1]]);
    }

    #[test]
    fn terminal_marking_is_per_definition() {
        let tools = [
            definition("bash", false, false),
            definition("submit", false, true),
            definition("read", true, false),
        ];
        let calls = [call("read"), call("read"), call("submit")];
        let groups = plan_groups(&calls, &tools, 4).unwrap();
        assert_eq!(groups, vec![vec![0, 1], vec![2]]);
        assert!(tools[1].terminal && !tools[0].terminal);
    }

    #[test]
    fn usage_sums_when_both_sides_are_known() {
        let mut total = Usage {
            input_tokens: Some(3),
            output_tokens: None,
        };
        add_usage(
            &mut total,
            Usage {
                input_tokens: Some(4),
                output_tokens: Some(2),
            },
        );
        assert_eq!(total.input_tokens, Some(7));
        assert_eq!(total.output_tokens, Some(2));
    }

    #[test]
    fn limits_are_validated() {
        assert!(RunLimits::default().validated().is_ok());
        assert!(
            RunLimits {
                max_steps: 0,
                ..RunLimits::default()
            }
            .validated()
            .is_err()
        );
        assert!(
            RunLimits {
                max_parallel_tools: 33,
                ..RunLimits::default()
            }
            .validated()
            .is_err()
        );
        assert!(
            RunLimits {
                repeated_batch_limit: 0,
                ..RunLimits::default()
            }
            .validated()
            .is_err()
        );
    }
}
