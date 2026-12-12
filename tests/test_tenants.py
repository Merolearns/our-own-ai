"""Multi-tenancy steps 1-2 (docs/multi-tenant-design.md sections 1-2):
additive schema, idempotent seed of tenants 1-3, dual-read config
resolution with dict fallback. Behaviour for the three existing
agents must be unchanged; these tests pin seed == hardcoded dicts and
byte-identical prompt rendering for Scoopy and Sales."""

import hashlib
import json
import sqlite3

import pytest

import app as agent_app
import rag
import store

SCOOPY_HOST = "scoopy.40.160.149.104.nip.io"
SALES_HOST = "sales.40.160.149.104.nip.io"
AGENTS_HOST = "agents.40.160.149.104.nip.io"


@pytest.fixture
def seeded(db):
    agent_app.seed_tenants(db)
    return db


def _count(db, table):
    with sqlite3.connect(db) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _execute(db, sql, params=()):
    with sqlite3.connect(db) as conn:
        conn.execute(sql, params)


# Seed == dicts -------------------------------------------------------------


def test_seed_creates_tenants_1_to_3(seeded):
    expected = [
        (1, "parcelco", "Parcelco"),
        (2, "scoopy-doog", "Scoopy Doog"),
        (3, "merolearns-studio", "Merolearns Studio"),
    ]
    for tenant_id, slug, name in expected:
        tenant = store.get_tenant(seeded, slug)
        assert tenant["id"] == tenant_id
        assert tenant["name"] == name
        assert tenant["status"] == "active"


@pytest.mark.parametrize(
    "slug,tenant_id,template,config_file",
    [
        ("parcelco", 1, "showcase", "active.json"),
        ("scoopy", 2, "support", "scoopy.json"),
        ("sales", 3, "lead", "sales.json"),
    ],
)
def test_seed_agent_equals_dicts(seeded, slug, tenant_id, template, config_file):
    row = store.get_agent(seeded, slug)
    assert row["tenant_id"] == tenant_id
    assert row["template"] == template
    assert row["status"] == "published"
    assert row["prompt_version"] == agent_app.AGENT_PROMPTS[slug]
    # Brand is the dict one-for-one, plus starters moved out of chat.html.
    assert row["brand"] == {
        **agent_app.AGENT_BRANDS[slug],
        "starters": agent_app.AGENT_STARTERS[slug],
    }
    config = json.loads((agent_app.ROOT / "config" / config_file).read_text())
    # Step 3 template settings ride along: tenant facts + anonymous chat.
    expected = {**config, "anonymous_chat": slug == "sales"}
    if slug in agent_app.SEED_FACTS:
        expected["facts"] = agent_app.SEED_FACTS[slug]
    assert row["config"] == expected
    assert row["doc_version"] == config["doc_version"]
    assert row["routing_version"] == config["routing_version"]


def test_seed_starters_match_chat_template():
    """AGENT_STARTERS mirrors templates/chat.html; if the template copy
    changes, this fails until the seed data follows."""
    template = (agent_app.ROOT / "templates" / "chat.html").read_text()
    for starters in agent_app.AGENT_STARTERS.values():
        for starter in starters:
            assert f'data-prompt="{starter["prompt"]}"' in template
            assert f'>{starter["label"]}</button>' in template


def test_seed_domains_equal_host_map_plus_showcase(seeded):
    for host, slug in agent_app.SEED_DOMAINS.items():
        assert store.agent_for_host(seeded, host) == slug
    assert agent_app.SEED_DOMAINS == {
        **agent_app.HOST_AGENTS,
        AGENTS_HOST: "parcelco",
    }


@pytest.mark.parametrize("slug", ["scoopy", "sales"])
def test_seeded_prompt_renders_byte_identical(seeded, slug):
    """Template prompt + seed facts == the pre-template prompt file,
    byte for byte (design step 3 verification)."""
    row = store.get_agent(seeded, slug)
    assert row["prompt_version"] == agent_app.AGENT_PROMPTS[slug]
    rendered = agent_app.render_prompt(
        row["prompt_version"], agent_app.agent_facts(seeded, slug)
    )
    assert rendered == agent_app.render_prompt(agent_app.LEGACY_PROMPTS[slug])
    assert "{{" not in rendered


def test_seed_is_idempotent_and_never_overwrites(seeded):
    _execute(
        seeded,
        "UPDATE agents SET brand_json = ? WHERE id = 'scoopy'",
        (json.dumps({"id": "scoopy", "name": "Edited"}),),
    )
    agent_app.seed_tenants(seeded)
    agent_app.seed_tenants(seeded)
    assert _count(seeded, "tenants") == 3
    assert _count(seeded, "agents") == 3
    assert _count(seeded, "tenant_domains") == 3
    # The owner edit survives reseeding.
    assert store.get_agent(seeded, "scoopy")["brand"]["name"] == "Edited"


# Additive migration on the production DB shape -----------------------------


def test_init_db_migrates_old_shape_db(tmp_path):
    """A pre-multi-tenancy database gains the new tables/columns with
    its rows intact, and init_db stays idempotent."""
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE
                NOT NULL, password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'customer', created_at TEXT NOT NULL);
            CREATE TABLE tickets (id INTEGER PRIMARY KEY, user_id INTEGER
                NOT NULL, order_id TEXT, subject TEXT NOT NULL,
                description TEXT NOT NULL, priority TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL);
            INSERT INTO users VALUES (1, 'demo', 'x', 'customer', '2026-01-01');
            INSERT INTO tickets VALUES (1, 1, '1001', 's', 'd', 'low',
                'open', '2026-01-01');
            """
        )
    store.init_db(path)
    store.init_db(path)  # second run is a no-op
    with sqlite3.connect(path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "tenants", "agents", "tenant_domains", "memberships",
            "documents", "usage_monthly",
        } <= tables
        user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        assert {"google_sub", "tenant_id", "email"} <= user_cols
        ticket_cols = {row[1] for row in conn.execute("PRAGMA table_info(tickets)")}
        assert "agent_id" in ticket_cols
        chunk_cols = {row[1] for row in conn.execute("PRAGMA table_info(chunks)")}
        assert "document_id" in chunk_cols
        event_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(guardrail_events)")
        }
        assert "agent_id" in event_cols
        # Existing rows intact; new columns NULL until later steps fill them.
        assert conn.execute("SELECT username, tenant_id, email FROM users").fetchone() == (
            "demo", None, None,
        )
        # Step 4 backfill: the order ticket is Parcelco's.
        assert conn.execute("SELECT subject, agent_id FROM tickets").fetchone() == (
            "s", "parcelco",
        )
    # Seeding works on the migrated database too.
    agent_app.seed_tenants(path)
    assert _count(path, "tenants") == 3


# Dual-read resolution ------------------------------------------------------


@pytest.mark.parametrize(
    "host,expected",
    [
        (SCOOPY_HOST, "scoopy"),
        ("SCOOPY.40.160.149.104.NIP.IO", "scoopy"),
        (SCOOPY_HOST + ":443", "scoopy"),
        (SALES_HOST, "sales"),
        (AGENTS_HOST, "parcelco"),
        ("localhost", "parcelco"),
        ("example.com", "parcelco"),
        (None, "parcelco"),
    ],
)
def test_resolve_agent_dual_read_matches_dict_behaviour(seeded, host, expected):
    assert agent_app.resolve_agent(host, seeded) == expected
    assert agent_app.resolve_agent(host) == expected


def test_resolve_agent_reads_db_first(seeded):
    """Repointing the domain row changes resolution: the DB wins."""
    _execute(
        seeded,
        "UPDATE tenant_domains SET agent_id = 'sales' WHERE host = ?",
        (SCOOPY_HOST,),
    )
    assert agent_app.resolve_agent(SCOOPY_HOST, seeded) == "sales"


def test_resolve_agent_dict_fallback_is_logged(seeded, caplog):
    _execute(seeded, "DELETE FROM tenant_domains WHERE host = ?", (SCOOPY_HOST,))
    with caplog.at_level("INFO", logger="app"):
        assert agent_app.resolve_agent(SCOOPY_HOST, seeded) == "scoopy"
    assert "agent config fallback" in caplog.text


def test_agent_brand_reads_db_first(seeded):
    brand = agent_app.agent_brand(seeded, "scoopy")
    assert brand["name"] == "Scoopy Doog"
    assert brand["starters"] == agent_app.AGENT_STARTERS["scoopy"]
    _execute(
        seeded,
        "UPDATE agents SET brand_json = ? WHERE id = 'scoopy'",
        (json.dumps({"id": "scoopy", "name": "Edited Name"}),),
    )
    brand = agent_app.agent_brand(seeded, "scoopy")
    assert brand["name"] == "Edited Name"
    # Partial rows merge over the dict: template keys never blank out.
    assert brand["chat_heading"] == agent_app.AGENT_BRANDS["scoopy"]["chat_heading"]


def test_agent_brand_dict_fallback_is_logged(db, caplog):
    with caplog.at_level("INFO", logger="app"):
        assert agent_app.agent_brand(db, "sales") == agent_app.AGENT_BRANDS["sales"]
    assert "agent config fallback" in caplog.text


def test_agent_prompt_version_reads_db_first(seeded):
    assert agent_app.agent_prompt_version(seeded, "scoopy", "fallback") == "support.v1"
    _execute(
        seeded, "UPDATE agents SET prompt_version = 'scoopy.v1' WHERE id = 'scoopy'"
    )
    assert agent_app.agent_prompt_version(seeded, "scoopy", "fallback") == "scoopy.v1"


def test_agent_prompt_version_dict_fallback_is_logged(db, caplog):
    with caplog.at_level("INFO", logger="app"):
        assert agent_app.agent_prompt_version(db, "sales", "sales.v2") == "sales.v2"
    assert "agent config fallback" in caplog.text


def test_create_app_seeds_tenants(tmp_path):
    path = str(tmp_path / "app.db")
    agent_app.create_app(db_path=path, embedder=None, reranker=None)
    assert _count(path, "tenants") == 3
    assert _count(path, "agents") == 3
    assert store.agent_for_host(path, SCOOPY_HOST) == "scoopy"
    # Documents seeded and ingested from the DB at startup.
    for slug in agent_app.AGENTS:
        assert store.list_documents(path, slug)
        assert store.count_chunks(path, slug) > 0


# Config dual-read ----------------------------------------------------------


def test_agent_config_reads_db_first(seeded):
    config = agent_app.agent_config(seeded, "scoopy")
    file_config = json.loads(
        (agent_app.ROOT / "config" / "scoopy.json").read_text()
    )
    assert config == {
        **file_config,
        "facts": agent_app.SEED_FACTS["scoopy"],
        "anonymous_chat": False,
    }
    _execute(seeded, "UPDATE agents SET doc_version = 7 WHERE id = 'scoopy'")
    assert agent_app.agent_config(seeded, "scoopy")["doc_version"] == 7


def test_agent_config_file_fallback_is_logged(db, caplog):
    with caplog.at_level("INFO", logger="app"):
        config = agent_app.agent_config(db, "sales")
    assert config["prompt_version"] == "lead.v1"
    assert "agent config fallback" in caplog.text


# Documents in DB (design step 2) -------------------------------------------


@pytest.mark.parametrize("slug", ["parcelco", "scoopy", "sales"])
def test_seed_documents_equal_files(seeded, slug):
    documents = store.list_documents(seeded, slug)
    files = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted((agent_app.ROOT / "data" / slug).glob("*.md"))
        if path.name not in rag.SKIP_DOCS
    }
    assert {d["doc_id"] for d in documents} == set(files)
    for document in documents:
        markdown = files[document["doc_id"]]
        assert document["markdown"] == markdown
        assert document["source"] == "seed"
        assert document["title"] == rag.document_title(document["doc_id"], markdown)
        assert document["content_hash"] == hashlib.sha256(
            markdown.encode("utf-8")
        ).hexdigest()


def test_seed_document_follows_file_but_never_owner_edit(seeded):
    store.seed_document(seeded, "scoopy", "faq.md", "New", "# New\n\nUpdated.")
    document = next(
        d for d in store.list_documents(seeded, "scoopy") if d["doc_id"] == "faq.md"
    )
    assert document["markdown"] == "# New\n\nUpdated."
    _execute(
        seeded,
        "UPDATE documents SET source = 'form', markdown = 'owner edit'"
        " WHERE agent_id = 'scoopy' AND doc_id = 'faq.md'",
    )
    store.seed_document(seeded, "scoopy", "faq.md", "Newer", "# Newer\n\nAgain.")
    document = next(
        d for d in store.list_documents(seeded, "scoopy") if d["doc_id"] == "faq.md"
    )
    assert document["markdown"] == "owner edit"


@pytest.mark.parametrize("slug", ["parcelco", "scoopy", "sales"])
def test_ingest_from_db_chunks_identical_to_file_ingest(seeded, tmp_path, slug):
    rag.ingest_documents(seeded, slug, rag.FakeEmbedder())
    from_db = [
        (c["doc_id"], c["title"], c["section"], c["chunk_index"], c["text"])
        for c in store.list_chunks(seeded, slug)
    ]
    assert from_db
    assert all(
        c["document_id"] is not None for c in store.list_chunks(seeded, slug)
    )
    other = str(tmp_path / "file.db")
    store.init_db(other)
    rag.ingest_docs(other, slug, agent_app.ROOT / "data" / slug, rag.FakeEmbedder())
    from_files = [
        (c["doc_id"], c["title"], c["section"], c["chunk_index"], c["text"])
        for c in store.list_chunks(other, slug)
    ]
    assert from_db == from_files


def test_ingest_from_db_screens_secrets_loudly(seeded):
    bad = "# Bad\n\nMy key is " + "sk-" + "a" * 24
    store.seed_document(seeded, "scoopy", "bad.md", "Bad", bad)
    with pytest.raises(ValueError, match="secret pattern"):
        rag.ingest_documents(seeded, "scoopy", rag.FakeEmbedder())
    assert store.list_chunks(seeded, "scoopy") == []


def test_ensure_ingested_documents_only_rebuilds_when_needed(seeded):
    embedder = rag.FakeEmbedder()
    assert rag.ensure_ingested_documents(seeded, "sales", embedder) is True
    assert rag.ensure_ingested_documents(seeded, "sales", embedder) is False
