//! Generic dispatch decisions: capacity admission, retry/stall backoff and the
//! per-tick plan.
//!
//! Business rules stay with the application: it orders the candidates and says
//! which failure is retryable. This module only turns that into admission and
//! timing decisions, so both sides can be tested without a database.

use ipc_storage::WorkItem;
use ipc_types::{Result, SdkError};
use serde::{Deserialize, Serialize};

/// Backoff ladder and stall handling. Defaults mirror the application.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RetryPolicy {
    pub backoff_seconds: Vec<u64>,
    pub stall_before_defer: u32,
    pub defer_seconds: u64,
}

impl Default for RetryPolicy {
    fn default() -> Self {
        Self {
            backoff_seconds: vec![10, 30, 90, 300],
            stall_before_defer: 3,
            defer_seconds: 180,
        }
    }
}

impl RetryPolicy {
    pub fn validated(&self) -> Result<()> {
        if self.backoff_seconds.is_empty()
            || self.stall_before_defer == 0
            || self.defer_seconds == 0
            || self.backoff_seconds.contains(&0)
        {
            return Err(SdkError::Config);
        }
        Ok(())
    }

    /// Delay before an item may be retried. Past the ladder it stops retrying.
    pub fn retry_delay(&self, attempts: u32) -> Option<u64> {
        if attempts == 0 {
            return Some(0);
        }
        self.backoff_seconds
            .get(attempts.saturating_sub(1) as usize)
            .copied()
    }
}

/// How the application classifies one finished attempt.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Outcome {
    Retryable,
    Fatal,
    Stalled,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FailureAction {
    pub retry_after_seconds: Option<u64>,
    pub stalled: bool,
}

/// Turn a classified failure into "when may this run again", if ever.
pub fn failure_action(
    policy: &RetryPolicy,
    outcome: Outcome,
    attempts: u32,
    stalls: u32,
) -> FailureAction {
    match outcome {
        Outcome::Fatal => FailureAction {
            retry_after_seconds: None,
            stalled: false,
        },
        Outcome::Retryable => FailureAction {
            retry_after_seconds: policy.retry_delay(attempts),
            stalled: false,
        },
        Outcome::Stalled => {
            let stalls = stalls.saturating_add(1);
            FailureAction {
                retry_after_seconds: if stalls >= policy.stall_before_defer {
                    Some(policy.defer_seconds)
                } else {
                    policy.retry_delay(attempts)
                },
                stalled: true,
            }
        }
    }
}

/// How many of the requested starts fit right now.
pub fn admit(requested: usize, active: usize, capacity: usize) -> usize {
    capacity.saturating_sub(active).min(requested)
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TickPlan {
    /// Candidate indexes to start now, in the order the application supplied.
    pub dispatch: Vec<usize>,
    /// Candidates that fit later; their order is preserved.
    pub deferred: Vec<usize>,
    /// Entries the application was told to skip, kept for the caller's log.
    pub skipped: Vec<usize>,
}

/// Plan one tick. \`candidates\` are item indexes in the order the application
/// wants them started; \`skip\` marks candidates that are not startable now
/// (backoff, missing member, and so on).
pub fn plan_tick(
    candidates: &[usize],
    skip: &[bool],
    active: usize,
    capacity: usize,
) -> Result<TickPlan> {
    if candidates.len() != skip.len() {
        return Err(SdkError::Config);
    }
    let mut plan = TickPlan {
        dispatch: Vec::new(),
        deferred: Vec::new(),
        skipped: Vec::new(),
    };
    for (position, index) in candidates.iter().copied().enumerate() {
        if skip[position] {
            plan.skipped.push(index);
        } else {
            plan.deferred.push(index);
        }
    }
    let room = admit(plan.deferred.len(), active, capacity);
    plan.dispatch = plan.deferred.drain(..room).collect();
    Ok(plan)
}

/// Convenience wrapper over work items: the indexes are positions in \`items\`.
pub fn plan_tick_for(items: &[WorkItem], active: usize, capacity: usize) -> Result<TickPlan> {
    let candidates: Vec<usize> = (0..items.len()).collect();
    let skip: Vec<bool> = items.iter().map(|item| item.status != "open").collect();
    plan_tick(&candidates, &skip, active, capacity)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn item(key: &str, status: &str) -> WorkItem {
        WorkItem {
            scope_id: "scope".into(),
            item_key: key.into(),
            status: status.into(),
            question: String::new(),
            delivery: String::new(),
            member: String::new(),
            attempts: 0,
            lease_owner: None,
            lease_token: None,
        }
    }

    #[test]
    fn ladder_walks_the_backoff_and_then_stops() {
        let policy = RetryPolicy::default();
        assert_eq!(policy.retry_delay(0), Some(0));
        assert_eq!(policy.retry_delay(1), Some(10));
        assert_eq!(policy.retry_delay(4), Some(300));
        assert_eq!(policy.retry_delay(5), None);
        assert!(policy.validated().is_ok());
        assert!(
            RetryPolicy {
                backoff_seconds: vec![],
                ..RetryPolicy::default()
            }
            .validated()
            .is_err()
        );
    }

    #[test]
    fn failures_map_to_retry_or_defer() {
        let policy = RetryPolicy::default();
        assert_eq!(
            failure_action(&policy, Outcome::Fatal, 1, 0),
            FailureAction {
                retry_after_seconds: None,
                stalled: false
            }
        );
        assert_eq!(
            failure_action(&policy, Outcome::Retryable, 2, 0).retry_after_seconds,
            Some(30)
        );
        // Stall count only reaches the defer window on the third report.
        assert_eq!(
            failure_action(&policy, Outcome::Stalled, 1, 0).retry_after_seconds,
            Some(10)
        );
        assert_eq!(
            failure_action(&policy, Outcome::Stalled, 1, 2).retry_after_seconds,
            Some(180)
        );
        assert!(failure_action(&policy, Outcome::Stalled, 1, 2).stalled);
    }

    #[test]
    fn admission_never_exceeds_capacity() {
        assert_eq!(admit(5, 0, 3), 3);
        assert_eq!(admit(5, 2, 3), 1);
        assert_eq!(admit(5, 3, 3), 0);
        assert_eq!(admit(5, 9, 3), 0);
    }

    #[test]
    fn a_tick_admits_in_order_and_defers_the_rest() {
        let candidates = [2, 0, 1];
        let skip = [false, true, false];
        let plan = plan_tick(&candidates, &skip, 1, 2).unwrap();
        assert_eq!(plan.dispatch, vec![2]);
        assert_eq!(plan.deferred, vec![1]);
        assert_eq!(plan.skipped, vec![0]);
        assert!(plan_tick(&candidates, &[false], 0, 1).is_err());
    }

    #[test]
    fn only_open_items_are_candidates() {
        let items = [item("a", "open"), item("b", "claimed"), item("c", "open")];
        let plan = plan_tick_for(&items, 0, 10).unwrap();
        assert_eq!(plan.dispatch, vec![0, 2]);
        assert_eq!(plan.skipped, vec![1]);
    }
}
