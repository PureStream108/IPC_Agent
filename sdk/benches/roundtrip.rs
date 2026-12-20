//! Compare identical UTF-8 message arrays with the Python peer on the same host.
use ipc_sdk::{Client, Message, ModelConfig, Role, Uuid};
use std::hint::black_box;
use std::time::Instant;

fn report(name: &str, mut samples: Vec<u128>) {
    samples.sort_unstable();
    println!("Rust {name} p50={} ns p95={} ns", samples[50], samples[95]);
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let url = std::env::var("IPC_SDK_TEST_URL")?;
    let id = Uuid::parse_str(&std::env::var("IPC_BENCH_ID")?)?;
    let client = Client::connect(&url, ModelConfig::mock(), 8192).await?;
    let session = client.resume(id).await?;
    let expected: Vec<_> = (0..50)
        .flat_map(|n| {
            [Role::User, Role::Assistant].map(|role| {
                Message::new(role, format!("Meeting {n}: {}", "纪要 notes ".repeat(16)))
            })
        })
        .collect();
    let mut ser = Vec::new();
    let mut reads = Vec::new();
    for i in 0..111 {
        let start = Instant::now();
        let bytes = serde_json::to_vec(black_box(&expected))?;
        let parsed: Vec<Message> = serde_json::from_slice(&bytes)?;
        let elapsed = start.elapsed().as_nanos();
        assert_eq!(expected, parsed);
        let start = Instant::now();
        let history = session.history(0, 50).await?;
        let duration = start.elapsed().as_nanos();
        assert_eq!(history, expected);
        if i >= 10 {
            ser.push(elapsed);
            reads.push(duration);
        }
    }
    report("json", ser);
    report("read", reads);
    client.close().await;
    Ok(())
}
