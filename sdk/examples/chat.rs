use ipc_sdk::{Client, ModelConfig};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let url = std::env::var("IPC_SDK_DATABASE_URL")?;
    let client = Client::connect(&url, ModelConfig::mock(), 8192).await?;
    let session = client.create_session().await?;
    let reply = session
        .send("Meeting notes: review the draft on Friday.")
        .await?;
    println!("{}", reply.text);
    client.close().await;
    Ok(())
}
