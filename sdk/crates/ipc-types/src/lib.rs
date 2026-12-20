use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, thiserror::Error)]
pub enum SdkError {
    #[error("invalid SDK configuration or input")]
    Config,
    #[error("invalid or incomplete text response")]
    Model,
    #[error("text response truncated; exchange not committed")]
    Truncated,
    #[error("model HTTP status {0}")]
    Http(u16),
    #[error("session storage unavailable")]
    Storage,
    #[error("schema version mismatch; check SDK migrations")]
    Version,
    #[error("unknown session")]
    Missing,
    #[error("conversation changed; reload before sending")]
    Conflict,
    #[error("operation cancelled")]
    Cancelled,
    #[error("tool execution failed: {0}")]
    Tool(String),
}
pub type Result<T> = std::result::Result<T, SdkError>;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Role {
    System,
    #[default]
    User,
    Assistant,
    Tool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolDefinition {
    pub name: String,
    pub description: String,
    /// JSON Schema for the arguments object.
    pub parameters: Value,
    /// Adjacent parallel-safe calls may run concurrently. Serial by default.
    #[serde(default)]
    pub parallel_safe: bool,
    /// Stop the loop after the group that ran this call.
    #[serde(default)]
    pub terminal: bool,
}

impl ToolDefinition {
    pub fn new(name: impl Into<String>, description: impl Into<String>, parameters: Value) -> Self {
        Self {
            name: name.into(),
            description: description.into(),
            parameters,
            parallel_safe: false,
            terminal: false,
        }
    }
    pub fn parallel(mut self, safe: bool) -> Self {
        self.parallel_safe = safe;
        self
    }
    pub fn terminal(mut self, terminal: bool) -> Self {
        self.terminal = terminal;
        self
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    /// Provider arguments object as received; never re-encoded before the host sees it.
    pub arguments: Value,
}

/// One transcript entry. Text-only exchanges keep the original wire shape:
/// extra fields are omitted when empty, so `{"role","content"}` stays the same.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct Message {
    pub role: Role,
    #[serde(default)]
    pub content: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub tool_calls: Vec<ToolCall>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
}

impl Message {
    pub fn new(role: Role, content: impl Into<String>) -> Self {
        Self {
            role,
            content: content.into(),
            ..Self::default()
        }
    }
    pub fn system(content: impl Into<String>) -> Self {
        Self::new(Role::System, content)
    }
    pub fn user(content: impl Into<String>) -> Self {
        Self::new(Role::User, content)
    }
    pub fn assistant(content: impl Into<String>) -> Self {
        Self::new(Role::Assistant, content)
    }
    /// Message carrying the host result for a tool call.
    pub fn tool_result(call_id: impl Into<String>, content: impl Into<String>) -> Self {
        Self {
            role: Role::Tool,
            content: content.into(),
            tool_calls: Vec::new(),
            tool_call_id: Some(call_id.into()),
        }
    }
    pub fn has_tool_calls(&self) -> bool {
        !self.tool_calls.is_empty()
    }
}

/// Per-request limits. `None` keeps the historical defaults.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RequestOptions {
    /// Whole-request deadline in seconds; validated to 1..=600.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timeout_seconds: Option<u64>,
    /// Provider output ceiling; validated to 1..=65536.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_output_tokens: Option<u32>,
}

#[derive(Default, Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Usage {
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TextResult {
    pub text: String,
    pub usage: Usage,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", content = "value", rename_all = "snake_case")]
pub enum TextEvent {
    Delta(String),
    /// Reasoning/thinking text some providers stream alongside the answer.
    Reasoning(String),
    /// Emitted after the provider finishes the turn, in provider order.
    ToolCall(ToolCall),
    Usage(Usage),
    Completed,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn text_message_keeps_its_wire_shape() {
        let wire = serde_json::to_value(Message::user("hi")).unwrap();
        assert_eq!(wire, json!({"role": "user", "content": "hi"}));
        let back: Message = serde_json::from_value(wire).unwrap();
        assert_eq!(back, Message::user("hi"));
    }

    #[test]
    fn tool_parts_round_trip() {
        let mut call = Message::assistant("");
        call.tool_calls.push(ToolCall {
            id: "call_1".into(),
            name: "bash".into(),
            arguments: json!({"cmd": "id"}),
        });
        let wire = serde_json::to_value(&call).unwrap();
        assert_eq!(wire["tool_calls"][0]["name"], "bash");
        let back: Message = serde_json::from_value(wire).unwrap();
        assert_eq!(back, call);
        assert!(back.has_tool_calls());
        let result = Message::tool_result("call_1", "uid=0");
        assert_eq!(result.role, Role::Tool);
        assert_eq!(result.tool_call_id.as_deref(), Some("call_1"));
        assert_eq!(Message::default().role, Role::User);
    }

    #[test]
    fn system_role_serializes_lowercase() {
        assert_eq!(serde_json::to_value(Role::System).unwrap(), json!("system"));
        assert_eq!(serde_json::to_value(Role::Tool).unwrap(), json!("tool"));
    }
}
