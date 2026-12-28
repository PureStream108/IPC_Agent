//! PostgreSQL storage for text and tool sessions.
use ipc_types::{Message, Result, Role, SdkError, TextResult};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgPool, postgres::PgPoolOptions, types::Json};
use uuid::Uuid;

pub const SCHEMA_VERSION: i32 = 5;

/// One working seat: who holds it, at which epoch, and the conversation it is
/// attached to. `session_ref` survives a handoff; `epoch` fences the old owner.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Seat {
    pub scope_id: String,
    pub seat_key: String,
    pub role: String,
    pub owner: String,
    pub epoch: i64,
    pub session_ref: Option<String>,
}

/// Who currently owns a dispatch scope, and the fencing epoch it holds.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EngineLease {
    pub scope_id: String,
    pub owner: String,
    pub epoch: i64,
}

/// Shadow projection of one application work item. The application keeps its
/// own history table; this row only mirrors the current state so the SDK can
/// eventually own dispatch without a second source of truth.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkItem {
    pub scope_id: String,
    pub item_key: String,
    pub status: String,
    pub question: String,
    pub delivery: String,
    pub member: String,
    pub attempts: i32,
    pub lease_owner: Option<String>,
    pub lease_token: Option<String>,
}

#[derive(Clone)]
pub struct Store(PgPool);

fn db_error(_: sqlx::Error) -> SdkError {
    SdkError::Storage
}

fn seat_row(row: (String, String, String, String, i64, Option<String>)) -> Seat {
    Seat {
        scope_id: row.0,
        seat_key: row.1,
        role: row.2,
        owner: row.3,
        epoch: row.4,
        session_ref: row.5,
    }
}

impl Store {
    pub async fn connect(url: &str) -> Result<Self> {
        let pool = PgPoolOptions::new()
            .max_connections(4)
            .connect(url)
            .await
            .map_err(db_error)?;
        let version = sqlx::query_scalar::<_, i32>(
            "SELECT version FROM ipc_sdk.schema_version WHERE singleton",
        )
        .fetch_optional(&pool)
        .await
        .map_err(
            |e| match e.as_database_error().and_then(|d| d.code()).as_deref() {
                Some("42P01" | "3F000") => SdkError::Version,
                _ => SdkError::Storage,
            },
        )?;
        if version != Some(SCHEMA_VERSION) {
            return Err(SdkError::Version);
        }
        Ok(Self(pool))
    }

    pub async fn close(&self) {
        self.0.close().await;
    }

    pub async fn create(&self) -> Result<Uuid> {
        let id = Uuid::new_v4();
        sqlx::query("INSERT INTO ipc_sdk.sessions(id) VALUES($1)")
            .bind(id)
            .execute(&self.0)
            .await
            .map_err(db_error)?;
        Ok(id)
    }

    pub async fn revision(&self, id: Uuid) -> Result<i64> {
        sqlx::query_scalar("SELECT revision FROM ipc_sdk.sessions WHERE id=$1")
            .bind(id)
            .fetch_optional(&self.0)
            .await
            .map_err(db_error)?
            .ok_or(SdkError::Missing)
    }

    /// Pagination is by complete exchange, not by message. A row with structured
    /// messages replays its own transcript; a legacy row is a prompt/reply pair.
    pub async fn history(&self, id: Uuid, after: i64, limit: i64) -> Result<Vec<Message>> {
        if after < 0 || !(1..=200).contains(&limit) {
            return Err(SdkError::Config);
        }
        self.revision(id).await?;
        let rows = sqlx::query_as::<_, (String, String, Option<Json<Vec<Message>>>)>(
            "SELECT prompt, reply, messages FROM ipc_sdk.turns WHERE session_id=$1 AND revision>$2 ORDER BY revision LIMIT $3",
        )
        .bind(id)
        .bind(after)
        .bind(limit)
        .fetch_all(&self.0)
        .await
        .map_err(db_error)?;
        let mut out = Vec::new();
        for (prompt, reply, structured) in rows {
            out.push(Message::user(prompt));
            match structured.map(|Json(messages)| messages) {
                Some(messages) if !messages.is_empty() => out.extend(messages),
                _ => out.push(Message::assistant(reply)),
            }
        }
        Ok(out)
    }

    /// Upsert the shadow projection of one work item.
    pub async fn shadow_work_item(&self, item: &WorkItem) -> Result<()> {
        sqlx::query(
            "INSERT INTO ipc_sdk.work_items(scope_id,item_key,status,question,delivery,member,attempts,lease_owner,lease_token,updated_at)
             VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,now())
             ON CONFLICT (scope_id,item_key) DO UPDATE SET
               status=EXCLUDED.status, question=EXCLUDED.question, delivery=EXCLUDED.delivery,
               member=EXCLUDED.member, attempts=EXCLUDED.attempts,
               lease_owner=EXCLUDED.lease_owner, lease_token=EXCLUDED.lease_token, updated_at=now()",
        )
        .bind(&item.scope_id)
        .bind(&item.item_key)
        .bind(&item.status)
        .bind(&item.question)
        .bind(&item.delivery)
        .bind(&item.member)
        .bind(item.attempts)
        .bind(&item.lease_owner)
        .bind(&item.lease_token)
        .execute(&self.0)
        .await
        .map_err(db_error)?;
        Ok(())
    }

    /// Append evidence. Re-recording the same observation is a no-op.
    pub async fn shadow_observation(
        &self,
        scope_id: &str,
        observation_id: &str,
        kind: &str,
        payload: &Value,
    ) -> Result<()> {
        sqlx::query(
            "INSERT INTO ipc_sdk.observations(scope_id,observation_id,kind,payload)
             VALUES($1,$2,$3,$4) ON CONFLICT (scope_id,observation_id) DO NOTHING",
        )
        .bind(scope_id)
        .bind(observation_id)
        .bind(kind)
        .bind(Json(payload.clone()))
        .execute(&self.0)
        .await
        .map_err(db_error)?;
        Ok(())
    }

    /// Record the verdict an evaluation produced for one item.
    pub async fn shadow_judgment(
        &self,
        scope_id: &str,
        item_key: &str,
        verdict: &str,
        reason: &str,
    ) -> Result<()> {
        sqlx::query(
            "INSERT INTO ipc_sdk.judgments(scope_id,item_key,verdict,reason,updated_at)
             VALUES($1,$2,$3,$4,now())
             ON CONFLICT (scope_id,item_key) DO UPDATE SET
               verdict=EXCLUDED.verdict, reason=EXCLUDED.reason, updated_at=now()",
        )
        .bind(scope_id)
        .bind(item_key)
        .bind(verdict)
        .bind(reason)
        .execute(&self.0)
        .await
        .map_err(db_error)?;
        Ok(())
    }

    /// Claim one work item. Expired or absent leases are free; a live lease is not.
    pub async fn claim_work_item(
        &self,
        scope_id: &str,
        item_key: &str,
        member: &str,
        lease_owner: &str,
        lease_token: &str,
        seconds: i64,
    ) -> Result<bool> {
        if seconds <= 0 {
            return Err(SdkError::Config);
        }
        let row = sqlx::query(
            "UPDATE ipc_sdk.work_items SET
               status='claimed', member=$3, lease_owner=$4, lease_token=$5,
               lease_expires_at=clock_timestamp()+make_interval(secs=>$6),
               attempts=attempts+1, updated_at=now()
             WHERE scope_id=$1 AND item_key=$2 AND status IN ('open','claimed')
               AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
             RETURNING item_key",
        )
        .bind(scope_id)
        .bind(item_key)
        .bind(member)
        .bind(lease_owner)
        .bind(lease_token)
        .bind(seconds)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.is_some())
    }

    /// Extend a live lease. A lost or fenced token returns false.
    pub async fn heartbeat_work_item(
        &self,
        scope_id: &str,
        item_key: &str,
        lease_token: &str,
        seconds: i64,
    ) -> Result<bool> {
        if seconds <= 0 {
            return Err(SdkError::Config);
        }
        let row = sqlx::query(
            "UPDATE ipc_sdk.work_items
             SET lease_expires_at=clock_timestamp()+make_interval(secs=>$4), updated_at=now()
             WHERE scope_id=$1 AND item_key=$2 AND lease_token=$3 AND status='claimed'
               AND lease_expires_at > clock_timestamp()
             RETURNING item_key",
        )
        .bind(scope_id)
        .bind(item_key)
        .bind(lease_token)
        .bind(seconds)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.is_some())
    }

    /// Hand an item back. The status decides whether it can be claimed again.
    pub async fn release_work_item(
        &self,
        scope_id: &str,
        item_key: &str,
        lease_token: &str,
        status: &str,
    ) -> Result<bool> {
        if !matches!(status, "open" | "claimed" | "done" | "dropped") {
            return Err(SdkError::Config);
        }
        let row = sqlx::query(
            "UPDATE ipc_sdk.work_items SET
               status=$4, member='', lease_owner=NULL, lease_token=NULL,
               lease_expires_at=NULL, updated_at=now()
             WHERE scope_id=$1 AND item_key=$2 AND lease_token=$3 AND status='claimed'
               AND lease_expires_at > clock_timestamp()
             RETURNING item_key",
        )
        .bind(scope_id)
        .bind(item_key)
        .bind(lease_token)
        .bind(status)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.is_some())
    }

    /// Take a seat. An expired seat is taken over with a higher epoch; a live one
    /// is not. \`session_ref\` is only written when this owner supplies one.
    pub async fn claim_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        role: &str,
        owner: &str,
        session_ref: Option<&str>,
        seconds: i64,
    ) -> Result<Option<Seat>> {
        if seconds <= 0 || owner.trim().is_empty() || seat_key.trim().is_empty() {
            return Err(SdkError::Config);
        }
        let row = sqlx::query_as::<_, (String, String, String, String, i64, Option<String>)>(
            "INSERT INTO ipc_sdk.seats(scope_id, seat_key, role, owner, epoch, session_ref, expires_at, updated_at)
             VALUES($1,$2,$3,$4,1,$5, clock_timestamp()+make_interval(secs=>$6), now())
             ON CONFLICT (scope_id, seat_key) DO UPDATE SET
               role=EXCLUDED.role,
               owner=EXCLUDED.owner,
               epoch=ipc_sdk.seats.epoch + 1,
               session_ref=COALESCE(EXCLUDED.session_ref, ipc_sdk.seats.session_ref),
               expires_at=clock_timestamp()+make_interval(secs=>$6),
               updated_at=now()
             WHERE ipc_sdk.seats.expires_at <= clock_timestamp()
                OR ipc_sdk.seats.owner = EXCLUDED.owner
             RETURNING scope_id, seat_key, role, owner, epoch, session_ref",
        )
        .bind(scope_id)
        .bind(seat_key)
        .bind(role)
        .bind(owner)
        .bind(session_ref)
        .bind(seconds)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.map(seat_row))
    }

    pub async fn heartbeat_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        owner: &str,
        epoch: i64,
        seconds: i64,
    ) -> Result<bool> {
        if seconds <= 0 {
            return Err(SdkError::Config);
        }
        let row = sqlx::query(
            "UPDATE ipc_sdk.seats SET expires_at=clock_timestamp()+make_interval(secs=>$5), updated_at=now()
             WHERE scope_id=$1 AND seat_key=$2 AND owner=$3 AND epoch=$4
               AND expires_at > clock_timestamp()
             RETURNING seat_key",
        )
        .bind(scope_id)
        .bind(seat_key)
        .bind(owner)
        .bind(epoch)
        .bind(seconds)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.is_some())
    }

    /// Replace the holder of a live seat while keeping its \`session_ref\`, which
    /// is what lets the new worker continue the same transcript.
    pub async fn handoff_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        from_owner: &str,
        from_epoch: i64,
        to_owner: &str,
        seconds: i64,
    ) -> Result<Option<Seat>> {
        if seconds <= 0 || to_owner.trim().is_empty() {
            return Err(SdkError::Config);
        }
        let row = sqlx::query_as::<_, (String, String, String, String, i64, Option<String>)>(
            "UPDATE ipc_sdk.seats SET
               owner=$5, epoch=epoch + 1, expires_at=clock_timestamp()+make_interval(secs=>$6), updated_at=now()
             WHERE scope_id=$1 AND seat_key=$2 AND owner=$3 AND epoch=$4
               AND expires_at > clock_timestamp()
             RETURNING scope_id, seat_key, role, owner, epoch, session_ref",
        )
        .bind(scope_id)
        .bind(seat_key)
        .bind(from_owner)
        .bind(from_epoch)
        .bind(to_owner)
        .bind(seconds)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.map(seat_row))
    }

    // Keep the epoch across releases, including reacquisition by the same owner.
    pub async fn release_seat(
        &self,
        scope_id: &str,
        seat_key: &str,
        owner: &str,
        epoch: i64,
    ) -> Result<bool> {
        let done = sqlx::query(
            "UPDATE ipc_sdk.seats SET owner='', session_ref=NULL, expires_at='-infinity', updated_at=now()
             WHERE scope_id=$1 AND seat_key=$2 AND owner=$3 AND epoch=$4
               AND expires_at > clock_timestamp()",
        )
        .bind(scope_id)
        .bind(seat_key)
        .bind(owner)
        .bind(epoch)
        .execute(&self.0)
        .await
        .map_err(db_error)?;
        Ok(done.rows_affected() == 1)
    }

    pub async fn seats(&self, scope_id: &str) -> Result<Vec<Seat>> {
        let rows = sqlx::query_as::<_, (String, String, String, String, i64, Option<String>)>(
            "SELECT scope_id, seat_key, role, owner, epoch, session_ref
             FROM ipc_sdk.seats WHERE scope_id=$1 AND expires_at > clock_timestamp() ORDER BY seat_key",
        )
        .bind(scope_id)
        .fetch_all(&self.0)
        .await
        .map_err(db_error)?;
        Ok(rows.into_iter().map(seat_row).collect())
    }

    /// Reopen every claim whose lease ran out, the way a crashed host is reaped.
    pub async fn expire_work_items(&self, scope_id: &str) -> Result<u64> {
        let done = sqlx::query(
            "UPDATE ipc_sdk.work_items SET
               status='open', member='', lease_owner=NULL, lease_token=NULL,
               lease_expires_at=NULL, updated_at=now()
             WHERE scope_id=$1 AND status='claimed' AND lease_expires_at <= clock_timestamp()",
        )
        .bind(scope_id)
        .execute(&self.0)
        .await
        .map_err(db_error)?;
        Ok(done.rows_affected())
    }

    /// Take the dispatch lease for a scope, taking over an expired one and
    /// bumping the epoch so an older holder is fenced.
    pub async fn acquire_engine_lease(
        &self,
        scope_id: &str,
        owner: &str,
        seconds: i64,
    ) -> Result<Option<EngineLease>> {
        if seconds <= 0 || owner.trim().is_empty() {
            return Err(SdkError::Config);
        }
        let row = sqlx::query_as::<_, (String, String, i64)>(
            "INSERT INTO ipc_sdk.engine_leases(scope_id, owner, epoch, expires_at, updated_at)
             VALUES($1,$2,1, clock_timestamp()+make_interval(secs=>$3), now())
             ON CONFLICT (scope_id) DO UPDATE SET
               owner=EXCLUDED.owner,
               epoch=ipc_sdk.engine_leases.epoch + 1,
               expires_at=clock_timestamp()+make_interval(secs=>$3),
               updated_at=now()
             WHERE ipc_sdk.engine_leases.expires_at <= clock_timestamp()
                OR ipc_sdk.engine_leases.owner = EXCLUDED.owner
             RETURNING scope_id, owner, epoch",
        )
        .bind(scope_id)
        .bind(owner)
        .bind(seconds)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.map(|(scope_id, owner, epoch)| EngineLease {
            scope_id,
            owner,
            epoch,
        }))
    }

    pub async fn renew_engine_lease(
        &self,
        scope_id: &str,
        owner: &str,
        epoch: i64,
        seconds: i64,
    ) -> Result<bool> {
        if seconds <= 0 {
            return Err(SdkError::Config);
        }
        let row = sqlx::query(
            "UPDATE ipc_sdk.engine_leases SET expires_at=clock_timestamp()+make_interval(secs=>$4), updated_at=now()
             WHERE scope_id=$1 AND owner=$2 AND epoch=$3
               AND expires_at > clock_timestamp()
             RETURNING scope_id",
        )
        .bind(scope_id)
        .bind(owner)
        .bind(epoch)
        .bind(seconds)
        .fetch_optional(&self.0)
        .await
        .map_err(db_error)?;
        Ok(row.is_some())
    }

    pub async fn release_engine_lease(
        &self,
        scope_id: &str,
        owner: &str,
        epoch: i64,
    ) -> Result<bool> {
        let done = sqlx::query(
            "UPDATE ipc_sdk.engine_leases SET owner='', expires_at='-infinity', updated_at=now()
             WHERE scope_id=$1 AND owner=$2 AND epoch=$3
               AND expires_at > clock_timestamp()",
        )
        .bind(scope_id)
        .bind(owner)
        .bind(epoch)
        .execute(&self.0)
        .await
        .map_err(db_error)?;
        Ok(done.rows_affected() == 1)
    }

    /// Read the shadow projection back, for consistency checks.
    pub async fn work_items(&self, scope_id: &str) -> Result<Vec<WorkItem>> {
        let rows = sqlx::query_as::<_, (String, String, String, String, String, String, i32, Option<String>, Option<String>)>(
            "SELECT scope_id,item_key,status,question,delivery,member,attempts,lease_owner,lease_token
             FROM ipc_sdk.work_items WHERE scope_id=$1 ORDER BY item_key",
        )
        .bind(scope_id)
        .fetch_all(&self.0)
        .await
        .map_err(db_error)?;
        Ok(rows
            .into_iter()
            .map(|row| WorkItem {
                scope_id: row.0,
                item_key: row.1,
                status: row.2,
                question: row.3,
                delivery: row.4,
                member: row.5,
                attempts: row.6,
                lease_owner: row.7,
                lease_token: row.8,
            })
            .collect())
    }

    pub async fn append(
        &self,
        id: Uuid,
        expected: i64,
        prompt: &str,
        result: &TextResult,
        messages: &[Message],
    ) -> Result<()> {
        let convert = |value: Option<u64>| {
            value
                .map(i64::try_from)
                .transpose()
                .map_err(|_| SdkError::Model)
        };
        let stored = if messages.is_empty() {
            None
        } else {
            // The transcript after the prompt holds assistant turns and tool
            // results only; a user or system message there would corrupt replay.
            if messages
                .iter()
                .any(|message| matches!(message.role, Role::User | Role::System))
            {
                return Err(SdkError::Config);
            }
            Some(Json(messages.to_vec()))
        };
        // Compare-and-swap and insert in a single statement. No connection is
        // occupied while waiting for a remote model.
        let update = sqlx::query(
            "WITH updated AS (
            UPDATE ipc_sdk.sessions SET revision=revision+1 WHERE id=$1 AND revision=$2 RETURNING revision
        ) INSERT INTO ipc_sdk.turns(session_id, revision, prompt, reply, input_tokens, output_tokens, messages)
        SELECT $1,revision,$3,$4,$5,$6,$7 FROM updated",
        )
        .bind(id)
        .bind(expected)
        .bind(prompt)
        .bind(&result.text)
        .bind(convert(result.usage.input_tokens)?)
        .bind(convert(result.usage.output_tokens)?)
        .bind(stored)
        .execute(&self.0)
        .await
        .map_err(db_error)?;
        if update.rows_affected() != 1 {
            return Err(SdkError::Conflict);
        }
        Ok(())
    }
}
