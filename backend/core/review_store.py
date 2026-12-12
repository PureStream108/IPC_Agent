"""Read-only, project-scoped inputs for historical review."""

from dataclasses import dataclass, field
from contextlib import contextmanager


TERMINAL = frozenset(
    {"solved", "completed", "stopped", "timeout", "failed", "infra_error"}
)
POLICIES = {"goals", "platform_flags", "verified_flag"}


class NotTerminal(Exception):
    pass


@dataclass
class Snapshot:
    project: dict
    facts: list = field(default_factory=list)
    edges: list = field(default_factory=list)
    submissions: list = field(default_factory=list)
    receipts: list = field(default_factory=list)
    records: list = field(default_factory=list)

    @property
    def policy(self):
        policy = self.project["completion_policy"]
        if policy in POLICIES and self.project["linked"]:
            return "platform_flags"
        return policy if policy in POLICIES else "unknown"


@contextmanager
def review_transaction(db, pid):
    with db.connect() as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        project = c.execute(
            """SELECT status,completion_policy,created_at,flag_verified_at,
            ((NULLIF(trim(platform),'') IS NOT NULL AND NULLIF(trim(external_id),'') IS NOT NULL)
            OR EXISTS(SELECT 1 FROM competition_challenges WHERE project_id=p.id)) AS linked
            FROM projects p WHERE id=%s""",
            (pid,),
        ).fetchone()
        if not project:
            yield c, None
            return
        if project["status"] not in TERMINAL:
            raise NotTerminal
        yield c, Snapshot(project)


SUBMISSIONS = """SELECT f.id,f.status,f.created_at,f.verified_at,
    (f.source LIKE 'platform:%%' OR f.source LIKE 'competition:%%') AS platform_claim,
    (f.normalized_flag=NULLIF(trim(p.flag),'')) IS TRUE AS matches
    FROM flag_submissions f JOIN projects p ON p.id=f.project_id WHERE p.id=%s"""
RECEIPTS = """SELECT s.id,s.status,s.submitted_at,s.verdict->>'verdict' AS verdict,
    (NOT (s.verdict ? 'challenge_complete') OR s.verdict->'challenge_complete'='true'::jsonb) AS complete,
    (trim(s.candidate)=NULLIF(trim(p.flag),'')) IS TRUE AS matches
    FROM projects p JOIN competition_challenges ch ON ch.project_id=p.id
    JOIN competition_submissions s ON s.challenge_id=ch.id AND s.run_id=ch.run_id
    AND s.instance_generation=ch.instance_generation
    WHERE p.id=%s AND (NULLIF(trim(p.external_id),'') IS NULL OR p.external_id=ch.external_id)"""


def load_snapshot(db, pid, *, include_facts=True):
    with review_transaction(db, pid) as (c, s):
        if s is None:
            return None

        def rows(query):
            return c.execute(query, (pid,)).fetchall()

        if include_facts:
            s.facts = rows(
                "SELECT id,created_at FROM facts WHERE project_id=%s ORDER BY id"
            )
        s.edges = rows(
            "SELECT id,concluded_at FROM intents WHERE project_id=%s AND to_fact_id='goal' ORDER BY id"
        )
        if s.policy in {"platform_flags", "verified_flag"}:
            s.submissions = rows(SUBMISSIONS + " ORDER BY f.id")
        if s.policy == "platform_flags":
            s.receipts = rows(RECEIPTS + " ORDER BY s.id")
        if s.policy == "goals":
            s.records = rows("""SELECT id,kind,state,created_at,
              data->'required' AS required,data#>'{proof,goal_id}' AS proof_goal,
              data#>'{proof,evidence_ids}' AS evidence_ids,data#>'{proof,finding_ids}' AS finding_ids,
              data->'evidence_ids' AS finding_evidence,
              CASE WHEN kind='goal' THEN data#>'{proof,producer,instance_generation}'
                   ELSE data#>'{producer,instance_generation}' END AS generation,
              data#>'{reviews,-1,evidence_ids}' AS review_evidence,
              data#>>'{reviews,-1,outcome}' AS review_outcome,
              (data->>'sha256' ~ '^[0-9a-fA-F]{64}$') IS TRUE AS has_digest
              FROM pentest_records WHERE project_id=%s AND kind IN ('goal','finding','evidence') ORDER BY id""")
        return s
