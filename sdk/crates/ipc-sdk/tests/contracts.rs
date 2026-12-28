use ipc_sdk::*;

#[test]
fn shared_text_fixtures() {
    let fixtures: Vec<(String, usize)> =
        serde_json::from_str(include_str!("../../../tests/fixtures/text.json")).unwrap();
    for (text, expected) in fixtures {
        assert_eq!(estimate_text_tokens(&text), expected, "{text}");
    }
}

#[tokio::test]
#[ignore = "requires an isolated PostgreSQL database with SDK schema"]
async fn seat_handoff_keeps_the_session_and_bumps_the_epoch() {
    let url = std::env::var("IPC_SDK_TEST_URL").unwrap();
    let client = Client::connect(&url, ModelConfig::mock(), 128)
        .await
        .unwrap();
    let scope = Uuid::new_v4().to_string();
    let scope = scope.as_str();
    let first = client
        .claim_seat(
            scope,
            "primary",
            "solver",
            "worker-a",
            Some("session-1"),
            60,
        )
        .await
        .unwrap()
        .unwrap();
    assert_eq!(first.epoch, 1);
    // A live seat cannot be stolen, and the wrong epoch cannot renew it.
    assert!(
        client
            .claim_seat(scope, "primary", "solver", "worker-b", None, 60)
            .await
            .unwrap()
            .is_none()
    );
    assert!(
        !client
            .heartbeat_seat(scope, "primary", "worker-b", 1, 60)
            .await
            .unwrap()
    );
    let moved = client
        .handoff_seat(scope, "primary", "worker-a", 1, "worker-b", 60)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(moved.owner, "worker-b");
    assert_eq!(moved.epoch, 2);
    assert_eq!(moved.session_ref.as_deref(), Some("session-1"));
    // The replaced worker is fenced: it can neither renew nor release the seat.
    assert!(
        !client
            .heartbeat_seat(scope, "primary", "worker-a", 1, 60)
            .await
            .unwrap()
    );
    assert!(
        !client
            .release_seat(scope, "primary", "worker-a", 1)
            .await
            .unwrap()
    );
    assert!(
        client
            .heartbeat_seat(scope, "primary", "worker-b", 2, 60)
            .await
            .unwrap()
    );
    assert_eq!(client.seats(scope).await.unwrap(), vec![moved.clone()]);
    assert!(
        client
            .release_seat(scope, "primary", "worker-b", 2)
            .await
            .unwrap()
    );
    let next = client
        .claim_seat(scope, "primary", "solver", "worker-b", None, 60)
        .await
        .unwrap()
        .unwrap();
    assert!(next.epoch > moved.epoch);
    assert_eq!(next.session_ref, None);
    assert!(
        client
            .handoff_seat(scope, "primary", "worker-b", moved.epoch, "worker-c", 60)
            .await
            .unwrap()
            .is_none()
    );
    assert!(
        !client
            .release_seat(scope, "primary", "worker-b", moved.epoch)
            .await
            .unwrap()
    );
    assert!(
        client
            .release_seat(scope, "primary", "worker-b", next.epoch)
            .await
            .unwrap()
    );
    assert!(client.seats(scope).await.unwrap().is_empty());
    client.close().await;
}

#[tokio::test]
#[ignore = "requires an isolated PostgreSQL database with SDK schema"]
async fn tick_plan_reads_the_shadow_projection() {
    let url = std::env::var("IPC_SDK_TEST_URL").unwrap();
    let client = Client::connect(&url, ModelConfig::mock(), 128)
        .await
        .unwrap();
    let scope = "scope-tick";
    for (key, status) in [("a", "open"), ("b", "open"), ("c", "claimed")] {
        client
            .shadow_work_item(&WorkItem {
                scope_id: scope.into(),
                item_key: key.into(),
                status: status.into(),
                question: String::new(),
                delivery: String::new(),
                member: String::new(),
                attempts: 0,
                lease_owner: None,
                lease_token: None,
            })
            .await
            .unwrap();
    }
    // One slot: the first open item runs, the second waits, the claimed one is
    // reported as skipped rather than silently dropped.
    let plan = client.plan_tick(scope, 0, 1).await.unwrap();
    assert_eq!(plan.dispatch, vec![0]);
    assert_eq!(plan.deferred, vec![1]);
    assert_eq!(plan.skipped, vec![2]);
    let wider = client.plan_tick(scope, 0, 10).await.unwrap();
    assert_eq!(wider.dispatch, vec![0, 1]);
    let busy = client.plan_tick(scope, 1, 1).await.unwrap();
    assert!(busy.dispatch.is_empty());
    client.close().await;
}

#[tokio::test]
#[ignore = "requires an isolated PostgreSQL database with SDK schema"]
async fn work_and_engine_leases() {
    let url = std::env::var("IPC_SDK_TEST_URL").unwrap();
    let client = Client::connect(&url, ModelConfig::mock(), 128)
        .await
        .unwrap();
    let scope = Uuid::new_v4().to_string();
    let scope = scope.as_str();
    let item = WorkItem {
        scope_id: scope.into(),
        item_key: "task-1".into(),
        status: "open".into(),
        question: "q".into(),
        delivery: "d".into(),
        member: String::new(),
        attempts: 0,
        lease_owner: None,
        lease_token: None,
    };
    client.shadow_work_item(&item).await.unwrap();

    // One claim wins; a second claim on a live lease loses.
    assert!(
        client
            .claim_work_item(scope, "task-1", "amber", "host-a", "tok-a", 60)
            .await
            .unwrap()
    );
    assert!(
        !client
            .claim_work_item(scope, "task-1", "pearl", "host-b", "tok-b", 60)
            .await
            .unwrap()
    );
    // A wrong token cannot renew or release.
    assert!(
        !client
            .heartbeat_work_item(scope, "task-1", "tok-b", 60)
            .await
            .unwrap()
    );
    assert!(
        client
            .heartbeat_work_item(scope, "task-1", "tok-a", 60)
            .await
            .unwrap()
    );
    // Hand the item back, then finish it from a second host.
    assert!(
        client
            .release_work_item(scope, "task-1", "tok-a", "open")
            .await
            .unwrap()
    );
    assert!(
        client
            .claim_work_item(scope, "task-1", "pearl", "host-b", "tok-b2", 60)
            .await
            .unwrap()
    );
    assert!(
        client
            .release_work_item(scope, "task-1", "tok-b2", "done")
            .await
            .unwrap()
    );
    // A crashed host loses its claim by expiry alone.
    let second = WorkItem {
        scope_id: scope.into(),
        item_key: "task-2".into(),
        status: "open".into(),
        question: "q2".into(),
        delivery: String::new(),
        member: String::new(),
        attempts: 0,
        lease_owner: None,
        lease_token: None,
    };
    client.shadow_work_item(&second).await.unwrap();
    assert!(
        client
            .claim_work_item(scope, "task-2", "amber", "host-a", "tok-exp", 1)
            .await
            .unwrap()
    );
    tokio::time::sleep(std::time::Duration::from_millis(1200)).await;
    assert!(
        !client
            .heartbeat_work_item(scope, "task-2", "tok-exp", 60)
            .await
            .unwrap()
    );
    assert!(
        !client
            .release_work_item(scope, "task-2", "tok-exp", "done")
            .await
            .unwrap()
    );
    assert_eq!(client.expire_work_items(scope).await.unwrap(), 1);
    let rows = client.work_items(scope).await.unwrap();
    let done = rows.iter().find(|row| row.item_key == "task-1").unwrap();
    assert_eq!(done.status, "done");
    assert_eq!(done.attempts, 2);
    let reopened = rows.iter().find(|row| row.item_key == "task-2").unwrap();
    assert_eq!(reopened.status, "open");
    assert_eq!(reopened.lease_token, None);

    // Engine lease: the first owner holds it, an expired one is taken over with
    // a higher epoch, and the old epoch can no longer renew.
    let first = client
        .acquire_engine_lease(scope, "engine-a", 60)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(first.epoch, 1);
    assert!(
        client
            .acquire_engine_lease(scope, "engine-b", 60)
            .await
            .unwrap()
            .is_none()
    );
    let takeover = client
        .acquire_engine_lease(scope, "engine-a", 1)
        .await
        .unwrap()
        .unwrap();
    let seat = client
        .claim_seat(scope, "timed", "solver", "worker", None, 1)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(takeover.epoch, 2);
    tokio::time::sleep(std::time::Duration::from_millis(1200)).await;
    assert!(
        !client
            .renew_engine_lease(scope, "engine-a", takeover.epoch, 60)
            .await
            .unwrap()
    );
    assert!(
        !client
            .heartbeat_seat(scope, "timed", "worker", seat.epoch, 60)
            .await
            .unwrap()
    );
    assert!(
        client
            .handoff_seat(scope, "timed", "worker", seat.epoch, "next", 60)
            .await
            .unwrap()
            .is_none()
    );
    let second = client
        .acquire_engine_lease(scope, "engine-b", 60)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(second.epoch, 3);
    assert!(
        !client
            .renew_engine_lease(scope, "engine-a", 2, 60)
            .await
            .unwrap()
    );
    assert!(
        client
            .renew_engine_lease(scope, "engine-b", 3, 60)
            .await
            .unwrap()
    );
    assert!(
        client
            .release_engine_lease(scope, "engine-b", 3)
            .await
            .unwrap()
    );
    let next = client
        .acquire_engine_lease(scope, "engine-b", 60)
        .await
        .unwrap()
        .unwrap();
    assert!(next.epoch > second.epoch);
    assert!(
        !client
            .release_engine_lease(scope, "engine-b", second.epoch)
            .await
            .unwrap()
    );
    assert!(
        client
            .renew_engine_lease(scope, "engine-b", next.epoch, 60)
            .await
            .unwrap()
    );
    assert!(
        client
            .release_engine_lease(scope, "engine-b", next.epoch)
            .await
            .unwrap()
    );
    client.close().await;
}

#[tokio::test]
#[ignore = "requires an isolated PostgreSQL database with SDK schema"]
async fn shadow_ledger_round_trip() {
    let url = std::env::var("IPC_SDK_TEST_URL").unwrap();
    let client = Client::connect(&url, ModelConfig::mock(), 128)
        .await
        .unwrap();
    let item = WorkItem {
        scope_id: "scope-contract".into(),
        item_key: "item-1".into(),
        status: "claimed".into(),
        question: "does it hold?".into(),
        delivery: "evidence file".into(),
        member: "amber".into(),
        attempts: 2,
        lease_owner: Some("amber".into()),
        lease_token: Some("token".into()),
    };
    client.shadow_work_item(&item).await.unwrap();
    client
        .shadow_observation(
            "scope-contract",
            "obs-1",
            "flag",
            &serde_json::json!({"ok": true}),
        )
        .await
        .unwrap();
    client
        .shadow_judgment("scope-contract", "item-1", "supported", "flag matched")
        .await
        .unwrap();
    assert_eq!(
        client.work_items("scope-contract").await.unwrap(),
        vec![item]
    );
    // Re-recording the same observation must not duplicate or overwrite it.
    client
        .shadow_observation(
            "scope-contract",
            "obs-1",
            "flag",
            &serde_json::json!({"ok": false}),
        )
        .await
        .unwrap();
    client.close().await;
}

#[tokio::test]
#[ignore = "requires an isolated PostgreSQL database with SDK schema"]
async fn committed_exchanges() {
    let url = std::env::var("IPC_SDK_TEST_URL").unwrap();
    let client = Client::connect(&url, ModelConfig::mock(), 128)
        .await
        .unwrap();
    let session = client.create_session().await.unwrap();
    let id = session.id();
    assert!(matches!(
        session.stream("cancel", |_| Err(SdkError::Cancelled)).await,
        Err(SdkError::Cancelled)
    ));
    assert!(session.history(0, 5).await.unwrap().is_empty());
    let mut events = vec![];
    let result = session
        .stream("hello", |e| {
            events.push(e);
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(result.text, "hello");
    assert_eq!(
        events,
        vec![
            TextEvent::Delta("hello".into()),
            TextEvent::Usage(Usage::default()),
            TextEvent::Completed
        ]
    );
    let other = client.resume(id).await.unwrap();
    other.send("second").await.unwrap();
    let page = session.history(1, 1).await.unwrap();
    assert_eq!(page.len(), 2);
    assert_eq!(page[0].content, "second");
    assert!(matches!(
        client.resume(Uuid::new_v4()).await,
        Err(SdkError::Missing)
    ));
    client.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[ignore = "requires an isolated PostgreSQL database with SDK schema"]
async fn tool_completion_follows_commit() {
    struct NoTools;
    impl ToolHandler for NoTools {
        fn execute(&self, _: ToolCall) -> ToolFuture {
            panic!("unexpected tool call")
        }
    }
    let url = std::env::var("IPC_SDK_TEST_URL").unwrap();
    let client = Client::connect(&url, ModelConfig::mock(), 128)
        .await
        .unwrap();
    let session = client.create_session().await.unwrap();
    let mut events = Vec::new();
    let result = session
        .run_tools(
            "loser",
            &[],
            &NoTools,
            RunLimits::default(),
            RequestOptions::default(),
            |event| {
                if matches!(event, TextEvent::Delta(_)) {
                    tokio::task::block_in_place(|| {
                        tokio::runtime::Handle::current().block_on(session.send("winner"))
                    })?;
                }
                events.push(event);
                Ok(())
            },
        )
        .await;
    assert!(matches!(result, Err(SdkError::Conflict)));
    assert_eq!(events, vec![TextEvent::Delta("loser".into())]);
    assert_eq!(
        session.history(0, 10).await.unwrap(),
        [Message::user("winner"), Message::assistant("winner")]
    );
    events.clear();
    session
        .run_tools(
            "next",
            &[],
            &NoTools,
            RunLimits::default(),
            RequestOptions::default(),
            |event| {
                events.push(event);
                Ok(())
            },
        )
        .await
        .unwrap();
    assert_eq!(
        events,
        vec![
            TextEvent::Delta("next".into()),
            TextEvent::Usage(Usage::default()),
            TextEvent::Completed
        ]
    );
    client.close().await;
}
