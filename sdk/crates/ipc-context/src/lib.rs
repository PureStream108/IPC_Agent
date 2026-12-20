use ipc_types::{Message, Result, Role, SdkError};

/// Approximation for budgeting plain text, not a provider tokenizer.
pub fn estimate_text_tokens(text: &str) -> usize {
    if text.is_empty() {
        return 0;
    }
    let mut cjk = 0;
    let mut other = 0;
    for c in text.chars() {
        match c as u32 {
            0x3000..=0x9fff | 0xac00..=0xd7af | 0xf900..=0xfaff | 0xff00..=0xffef => cjk += 1usize,
            _ => other += 1usize,
        }
    }
    (cjk as f64 / 2.2 + other as f64 / 3.8) as usize + 1
}

fn message_cost(message: &Message) -> usize {
    let mut cost = estimate_text_tokens(&message.content);
    if !message.tool_calls.is_empty()
        && let Ok(raw) = serde_json::to_string(&message.tool_calls)
    {
        cost += estimate_text_tokens(&raw);
    }
    cost
}

/// Leading system messages are kept whole; the rest is grouped into
/// indivisible exchanges of one user message plus its assistant reply and any
/// tool results. Never split a tool call from its results.
fn split_units(history: &[Message]) -> Result<(Vec<Message>, Vec<Vec<Message>>)> {
    let mut system = Vec::new();
    let mut index = 0;
    while index < history.len() && history[index].role == Role::System {
        system.push(history[index].clone());
        index += 1;
    }
    let mut units: Vec<Vec<Message>> = Vec::new();
    while index < history.len() {
        if history[index].role != Role::User {
            return Err(SdkError::Config);
        }
        let mut unit = vec![history[index].clone()];
        index += 1;
        let mut pending: Vec<String> = Vec::new();
        while index < history.len() {
            let current = &history[index];
            match current.role {
                Role::User => break,
                Role::Assistant => {
                    if !pending.is_empty()
                        || (current.content.trim().is_empty() && !current.has_tool_calls())
                    {
                        return Err(SdkError::Config);
                    }
                    pending = current
                        .tool_calls
                        .iter()
                        .map(|call| call.id.clone())
                        .collect();
                    unit.push(current.clone());
                    index += 1;
                }
                Role::Tool => {
                    let id = current.tool_call_id.as_deref().ok_or(SdkError::Config)?;
                    let position = pending
                        .iter()
                        .position(|declared| declared == id)
                        .ok_or(SdkError::Config)?;
                    pending.remove(position);
                    unit.push(current.clone());
                    index += 1;
                }
                Role::System => return Err(SdkError::Config),
            }
        }
        if !pending.is_empty() || unit.len() < 2 {
            return Err(SdkError::Config);
        }
        units.push(unit);
    }
    Ok((system, units))
}

/// Keep a contiguous suffix of complete exchanges. A preview of older turns
/// is for display only, never substituted for original author messages.
pub fn project(history: &[Message], prompt: &str, limit: usize) -> Result<Vec<Message>> {
    if prompt.trim().is_empty() || prompt.contains('\0') {
        return Err(SdkError::Config);
    }
    let (system, units) = split_units(history)?;
    let mut budget = limit
        .checked_sub(estimate_text_tokens(prompt) + 4)
        .ok_or(SdkError::Config)?;
    for message in &system {
        let cost = message_cost(message);
        if cost > budget {
            return Err(SdkError::Config);
        }
        budget -= cost;
    }
    let mut start = units.len();
    for unit in units.iter().rev() {
        let cost = 8 + unit.iter().map(message_cost).sum::<usize>();
        if cost > budget {
            break;
        }
        budget -= cost;
        start -= 1;
    }
    let mut messages = system;
    for unit in &units[start..] {
        messages.extend(unit.iter().cloned());
    }
    messages.push(Message::user(prompt));
    Ok(messages)
}

pub fn preview(history: &[Message]) -> String {
    history
        .iter()
        .rev()
        .take(6)
        .rev()
        .map(|m| {
            let excerpt: String = m.content.chars().take(100).collect();
            format!("{:?}: {}", m.role, excerpt)
        })
        .collect::<Vec<_>>()
        .join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;
    use ipc_types::ToolCall;
    use serde_json::json;

    #[test]
    fn text_edges() {
        assert_eq!(estimate_text_tokens(""), 0);
        assert_eq!(estimate_text_tokens("abcdefg"), 2);
        assert_eq!(estimate_text_tokens("中文测试文本"), 3);
        assert!(project(&[], "  ", 20).is_err());
        assert!(project(&[], &"a".repeat(5000), 20).is_err());
    }

    #[test]
    fn pairs_are_indivisible() {
        let h = [Message::user("abc"), Message::assistant("好")];
        assert_eq!(project(&h, "ok", 14).unwrap().len(), 1);
        assert_eq!(project(&h, "ok", 15).unwrap().len(), 3);
        assert_eq!(preview(&h), "User: abc\nAssistant: 好");
    }

    #[test]
    fn a_system_head_is_kept_and_counted() {
        let h = [
            Message::system("never_block"),
            Message::user("q"),
            Message::assistant("a"),
        ];
        let projected = project(&h, "next", 64).unwrap();
        assert_eq!(projected[0].role, Role::System);
        assert_eq!(projected.last().unwrap().content, "next");
        // The head alone must fit; otherwise the request is rejected instead of
        // silently dropping the rules that constrain the model.
        assert!(project(&h, "next", 4).is_err());
        assert!(project(&[Message::assistant("lone")], "q", 64).is_err());
    }

    #[test]
    fn tool_results_stay_with_their_call() {
        let mut call = Message::assistant("");
        call.tool_calls.push(ToolCall {
            id: "c1".into(),
            name: "bash".into(),
            arguments: json!({"cmd": "id"}),
        });
        let h = [
            Message::user("do it"),
            call,
            Message::tool_result("c1", "uid=0"),
            Message::user("next"),
            Message::assistant("ok"),
        ];
        let projected = project(&h, "again", 512).unwrap();
        assert_eq!(projected.len(), 6);
        assert_eq!(projected[2].role, Role::Tool);
        let tight = project(&h, "again", 30).unwrap();
        assert_eq!(tight.len(), 3, "only the last exchange fits");
        let mut orphan = h.to_vec();
        orphan[2] = Message::tool_result("missing", "uid=0");
        assert!(project(&orphan, "again", 512).is_err());
    }
}
