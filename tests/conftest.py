import os
import pathlib

import psycopg
import pytest

ADMIN_DB = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:54332/postgres"
)
# Se puede cambiar con TEST_DB_NAME para que dos sesiones de tests en paralelo
# (por ejemplo dos agentes trabajando a la vez) no se pisen la misma base.
TEST_DB_NAME = os.environ.get("TEST_DB_NAME", "handoff_test")
TEST_DB = ADMIN_DB.rsplit("/", 1)[0] + f"/{TEST_DB_NAME}"
MIGRATIONS = sorted(
    (pathlib.Path(__file__).parent.parent / "supabase" / "migrations").glob("*.sql")
)

# Orden inverso a las dependencias de clave ajena.
TABLES_TO_CLEAN = [
    "mensajes_enviados",
    "dm_mensajes",
    "dm_sugerencias",
    "dm_rastro",
    "message_signals",
    "decision_candidates",
    "hiring_signals",
    "target_accounts",
    "research_jobs",
    "slack_messages",
    "member_snapshots",
    "canales",
    "hilos",
    "seguimiento_canal",
    "eventos_canal",
    "miembros_nuevos",
    "resumenes_evento",
    "lista_notas",
    "lista_asistentes",
    "listas_evento",
    "resumenes_prioridad",
    "resumen_lineas_cerradas",
    "resumenes_saludos",
    "resultados_contacto",
    # La reserva de la sugerencia de cada aviso rojo (0058).
    "sugerencias_rojo",
    "avisos_rojos",
    "cierres_dia_rojos",
    "marcadores_rojos",
    "reportes_contratando_lineas",
    "reportes_contratando",
    "deliveries",
    "panel_users",
    "agent_actions",
    "llm_calls",
    "cost_events",
    "dossiers",
    "prospects",
    "secretos",
    "mcp_tokens",
    "oauth_tokens",
    "oauth_solicitudes",
    "oauth_sesiones",
    "oauth_clients",
    "oauth_intentos",
]

ENV_THAT_MUST_NOT_LEAK = [
    "SERPER_API_KEY",
    "SLACK_USER_TOKEN",
    "SLACK_D_COOKIE",
    "SLACK_CHANNEL_IDS",
    "HANDOFF_ALERT_WEBHOOK_URL",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
    "LANGFUSE_HOST",
    "HANDOFF_SLACK_BOT_TOKEN",
    "HANDOFF_SLACK_CHANNEL_ID",
    "SLACK_SIGNING_SECRET",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_FROM",
    "TWILIO_TO",
    "RESEND_API_KEY",
    "DIGEST_FROM",
    "DIGEST_TO",
    "ENRICHMENT_WEBHOOK_URL",
    "PANEL_URL",
    "UNIPILE_API_KEY",
    "UNIPILE_DSN",
    "UNIPILE_ACCOUNT_ID",
    "MCP_PUBLIC_URL",
    "SUPABASE_URL",
    "SUPABASE_PUBLISHABLE_KEY",
]


@pytest.fixture(scope="session")
def database_url() -> str:
    """Base propia para los tests, recreada en cada sesión desde las migraciones.
    Así los tests prueban además que las migraciones construyen el esquema
    desde cero, y nunca tocan los datos de desarrollo."""
    with psycopg.connect(ADMIN_DB, autocommit=True) as admin:
        admin.execute(f"drop database if exists {TEST_DB_NAME} with (force)")
        admin.execute(f"create database {TEST_DB_NAME}")
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        for migration in MIGRATIONS:
            conn.execute(migration.read_text())
    return TEST_DB


@pytest.fixture(autouse=True)
def test_environment(monkeypatch, database_url):
    """Los tests nunca llaman a OpenAI de verdad; load_settings() solo necesita
    que la variable exista. Valor obvio para que un uso accidental falle."""
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    # Si algún día hay claves reales en .env, load_dotenv las mete en el entorno
    # y los tests acabarían llamando a Serper, a Slack, a Langfuse o al webhook de verdad.
    for name in ENV_THAT_MUST_NOT_LEAK:
        monkeypatch.delenv(name, raising=False)


def _existing(cur, tables: list[str]) -> list[str]:
    cur.execute("select table_name from information_schema.tables where table_schema = 'public'")
    present = {row[0] for row in cur.fetchall()}
    return [t for t in tables if t in present]


@pytest.fixture
def conn(database_url):
    """Conexión limpia. Vacía las tablas antes de cada test, no después: así,
    cuando un test falla, sus filas siguen ahí para inspeccionarlas."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        with connection.cursor() as cur:
            cur.execute("select current_database()")
            database = cur.fetchone()[0]
            if database != TEST_DB_NAME:
                raise RuntimeError(
                    f"refusing to truncate {database!r}: tests only run on {TEST_DB_NAME}"
                )
            present = _existing(cur, TABLES_TO_CLEAN)
            if present:
                # Un solo TRUNCATE: en sentencias separadas choca con los locks
                # del pool y la suite se cae por deadlock.
                cur.execute(f"truncate table {', '.join(present)} restart identity cascade")
            # `config` no se vacía, pero el worker anota en ella el workspace del lector
            # (0041, `delivery/enlace_app.py`): sin esto, el test que arranca el bucle
            # le dejaría el enlace "Open in app" puesto a todos los que vengan detrás.
            cur.execute(
                "update config set value = '\"\"'::jsonb where key = 'founders_club_team_id'"
            )
            # La lista de quienes pueden usar el MCP remoto (0061) vuelve a estar vacía,
            # que es nadie: un test que necesita acceso lo pide él (`permitir_mcp`), y
            # ninguno lo hereda de otro.
            cur.execute("update config set value = '[]'::jsonb where key = 'mcp_emails'")
        yield connection


@pytest.fixture
def restore_config(conn):
    """La tabla config no se vacía entre tests (lleva los valores por defecto de
    las migraciones). Un test que la toca la deja como estaba al acabar."""
    with conn.cursor() as cur:
        cur.execute("select key, value::text from config")
        before = cur.fetchall()
    yield conn
    with conn.cursor() as cur:
        cur.execute("delete from config")
        for key, value in before:
            cur.execute("insert into config (key, value) values (%s, %s::jsonb)", (key, value))
