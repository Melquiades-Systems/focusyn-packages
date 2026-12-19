"""``focusyn`` — el CLI cliente. Habla HTTP con el gateway; el gateway autoriza por scopes.

Comandos (Fase 1):
  help / init / doctor / version  — onboarding y diagnóstico (credencial + hooks + toolchain)
  mcp install|status|uninstall    — emite la key de máquina y registra el MCP en Claude Code
  hooks install|status|uninstall  — automatiza `memory sync` en Claude Code (sin key inline)
  memory sync                     — reconcilia ~/.claude/projects/<proj>/memory/*.md con el corpus
  attachment upload               — sube un binario LOCAL por streaming multipart
  vault scaffold                  — instancia un template pack en un dossier
  deadcode                        — candidatos a dead code (100% local, no toca el gateway)

El de operador (Postgres directo: agent/user/org/tenant/credential/usage/source) es `focusynctl`,
en el paquete del gateway — nunca se distribuye.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import getpass
import json
import shutil
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
from typer.main import get_command

from focusyn_cli import __version__, auth, session
from focusyn_cli import config as cfg
from focusyn_cli import hooks as hooks_mod
from focusyn_cli import mcp as mcp_mod
from focusyn_cli.attachment_upload import AttachmentUploadClient
from focusyn_cli.cmd_admin import (
    agent_app,
    config_app,
    credential_app,
    org_app,
    tenant_app,
    usage_app,
    vault_app,
)
from focusyn_cli.cmd_read import read_app
from focusyn_cli.cmd_write import write_app
from focusyn_cli.config import Credential
from focusyn_cli.deadcode import (
    RepoReport,
    find_repos,
    is_calibrated,
    scan_repos,
    select_projects,
    to_json,
)
from focusyn_cli.http import CliError, GatewayClient, check_url, version_warning
from focusyn_cli.memory_sync import (
    DEFAULT_PROJECTS_ROOT,
    LOCK_WAIT_S,
    Action,
    MemoryProject,
    MemorySyncClient,
    PlanItem,
    ProjectSyncResult,
    apply_plan,
    body_hash_of,
    collect_memory_docs,
    discover_projects,
    load_journal,
    plan_project,
    project_for_slug,
    save_journal,
    sync_lock,
    write_memory_doc,
)

app = typer.Typer(help="CLI cliente de focusyn (HTTP; autorizado por scopes del gateway).")
memory_app = typer.Typer(help="Sync de memorias de Claude Code con el corpus (bidireccional).")
attachment_app = typer.Typer(help="Subida de binarios (adjuntos) por multipart.")
hooks_app = typer.Typer(help="Hooks de Claude Code que automatizan `memory sync`.")
mcp_app = typer.Typer(help="El MCP focusyn en Claude Code: emite la key y lo registra por vos.")
app.add_typer(memory_app, name="memory")
app.add_typer(attachment_app, name="attachment")
app.add_typer(hooks_app, name="hooks")
app.add_typer(mcp_app, name="mcp")
# Administración por HTTP (Fase 2). El gateway autoriza por scopes (403 si no alcanza).
app.add_typer(vault_app, name="vault")
app.add_typer(config_app, name="config")
app.add_typer(credential_app, name="credential")
app.add_typer(org_app, name="org")
app.add_typer(tenant_app, name="tenant")
app.add_typer(usage_app, name="usage")
app.add_typer(agent_app, name="agent")
# Lectura y escritura como comandos TOP-LEVEL (`focusyn read/search/ask`, `focusyn propose/apply`):
# se fusionan las command lists en vez de anidar sub-apps (evita `focusyn read read`).
app.registered_commands.extend(read_app.registered_commands)
app.registered_commands.extend(write_app.registered_commands)

_INVITE_PREFIX = "focusyn-invite:"


# --------------------------------------------------------------------------- #
# helpers de credencial
# --------------------------------------------------------------------------- #


def _resolve(
    profile: str | None, gateway_url: str | None, api_key: str | None, *, need_secret: bool
) -> Credential:
    """La credencial efectiva o un error accionable si falta gateway/secreto."""
    cred = cfg.resolve(profile=profile, gateway_url=gateway_url, api_key=api_key)
    if cred is None:
        raise CliError(
            "No hay gateway configurado. Corré `focusyn init` (o pasá --gateway-url / "
            "FOCUSYN_GATEWAY_URL).",
            code=2,
        )
    if need_secret and not cred.has_secret():
        raise CliError(
            "No hay credencial para este gateway. Corré `focusyn init` (o pasá --api-key / "
            "FOCUSYN_API_KEY).",
            code=2,
        )
    return cred


def _fail(exc: CliError) -> None:
    typer.secho(f"✗ {exc.message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=exc.code)


def _caps_detail(caps: dict[str, Any]) -> str:
    """``api X[, N vaults]`` — el conteo sólo si el gateway lo dio.

    La vista ANÓNIMA de ``/v1/capabilities`` ya no enumera vaults (sus nombres son datos de
    clientes): sin credencial la lista viene vacía, y "0 vaults" mentiría.
    """
    detail = f"api {caps.get('api_version', '?')}"
    vaults = caps.get("vaults") or []
    if vaults:
        detail += f", {len(vaults)} vaults"
    return detail


# --------------------------------------------------------------------------- #
# init — configura credencial + perfil
# --------------------------------------------------------------------------- #


def _decode_invite(blob: str) -> tuple[str, str]:
    """`focusyn-invite:<base64({url,key})>` → (url, key). Eleva CliError si no decodifica.

    La URL del blob la provee un TERCERO: se valida acá (https obligatorio) para que un invite
    malicioso no apunte el CLI a un gateway http:// del atacante.
    """
    raw = blob[len(_INVITE_PREFIX) :] if blob.startswith(_INVITE_PREFIX) else blob
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode()).decode())
        url, key = str(data["url"]), str(data["key"])
    except (binascii.Error, ValueError, KeyError, UnicodeDecodeError) as exc:
        raise CliError(f"--invite inválido (no es un blob focusyn-invite): {exc}") from exc
    return cfg.validate_gateway_url(url, source="--invite"), key


@app.command("init")
def init(
    invite: Annotated[
        str | None,
        typer.Option(
            "--invite", help="Blob `focusyn-invite:…` con URL + key (evita copiar a mano)."
        ),
    ] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", help="URL del gateway (default: la pública).")
    ] = None,
    api_key: Annotated[
        str | None,
        typer.Option(
            "--api-key",
            help="Key no-interactiva (scripting/CI). Inline queda en el historial del shell; "
            "sin el flag se pide oculta.",
        ),
    ] = None,
    profile: Annotated[
        str, typer.Option("--profile", help="Nombre del perfil a guardar.")
    ] = "default",
    with_mcp: Annotated[
        bool, typer.Option("--with-mcp", help="Registrar además el MCP focusyn en Claude Code.")
    ] = False,
    no_key: Annotated[
        bool, typer.Option("--no-key", help="Guardar sólo la URL (acceso público, sin credencial).")
    ] = False,
) -> None:
    """Crea ``~/.config/focusyn/config.toml`` (0600). Valida la URL ANTES de pedir la key."""
    try:
        key: str | None
        if invite:
            url, key = _decode_invite(invite)
        else:
            url = gateway_url or typer.prompt("Gateway URL", default=cfg.DEFAULT_GATEWAY_URL)
            key = api_key

        # Validar la URL contra /v1/capabilities (público) ANTES de pedir credencial: distingue
        # "URL mal escrita" de "credencial mala".
        caps = check_url(Credential(gateway_url=url))
        typer.secho(f"✓ gateway {url} ({_caps_detail(caps)})", fg=typer.colors.GREEN)

        if not invite and not no_key and key is None:
            key = (
                getpass.getpass(
                    "API key (scope según lo que vayas a hacer; vacío = sólo lectura pública): "
                ).strip()
                or None
            )

        config = cfg.load_config()
        config.profiles[profile] = Credential(gateway_url=url, api_key=key)
        if profile == "default" or not config.profiles.get(config.default_profile):
            config.default_profile = profile
        path = cfg.save_config(config)
        typer.secho(f"✓ perfil '{profile}' guardado en {path} (0600)", fg=typer.colors.GREEN)

        warn = version_warning(caps)
        if warn:
            typer.secho(f"  ⚠ {warn}", fg=typer.colors.YELLOW, err=True)

        if with_mcp:
            _register_mcp(url, key)

        typer.echo("Probá `focusyn doctor` para verificar la credencial y los hooks.")
    except CliError as exc:
        _fail(exc)


def _register_mcp(url: str, key: str | None) -> None:
    """Registra el MCP con la key que YA se acaba de configurar (atajo de `init --with-mcp`).

    No emite una key nueva: para eso está `focusyn mcp install`, que pide una de máquina acotada.
    """
    if not key:
        typer.secho(
            "  ⚠ sin API key no registro el MCP (necesita el header). Después de un `login`, "
            "corré `focusyn mcp install` (emite una key de máquina).",
            fg=typer.colors.YELLOW,
        )
        return
    try:
        mcp_url = mcp_mod.add(mcp_mod.DEFAULT_SERVER_NAME, url, key)
    except CliError as exc:
        typer.secho(f"  ⚠ {exc.message}", fg=typer.colors.YELLOW, err=True)
        return
    typer.secho(f"✓ MCP focusyn registrado ({mcp_url})", fg=typer.colors.GREEN)


# --------------------------------------------------------------------------- #
# login — usuario de la web (JWT)
# --------------------------------------------------------------------------- #


@app.command("login")
def login(
    username: Annotated[
        str | None, typer.Option("--username", "-u", help="Usuario de la web.")
    ] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
    profile: Annotated[str, typer.Option("--profile")] = "default",
) -> None:
    """Login con el usuario de la web (JWT). Guarda access+refresh en el perfil (0600).

    Un Bearer lleva tus scopes y tu tenant → hacés lo que tus scopes permiten (403 donde no). El
    access se renueva solo con el refresh; para el hook de memory sync usá una API key (`init`).
    """
    try:
        config = cfg.load_config()
        base = config.profiles.get(profile)
        url = (
            gateway_url
            or (base.gateway_url if base else None)
            or typer.prompt("Gateway URL", default=cfg.DEFAULT_GATEWAY_URL)
        )
        check_url(Credential(gateway_url=url))  # valida la URL antes de pedir credenciales
        user = username or typer.prompt("Usuario")
        password = getpass.getpass("Contraseña: ")
        tokens = auth.login(url, user, password)
    except CliError as exc:
        _fail(exc)
        return

    entry = config.profiles.get(profile) or Credential(gateway_url=url)
    entry.gateway_url = url
    entry.access_token = tokens.access_token
    entry.refresh_token = tokens.refresh_token
    entry.api_key = None  # login y api_key son excluyentes en un perfil
    config.profiles[profile] = entry
    if not config.profiles.get(config.default_profile):
        config.default_profile = profile
    cfg.save_config(config)
    typer.secho(f"✓ login OK como '{user}'  → perfil '{profile}' (0600)", fg=typer.colors.GREEN)
    typer.echo("Probá `focusyn doctor` para ver tus scopes.")


# --------------------------------------------------------------------------- #
# doctor — diagnóstico
# --------------------------------------------------------------------------- #


@app.command("doctor")
def doctor(
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    gateway_url: Annotated[str | None, typer.Option("--gateway-url")] = None,
) -> None:
    """Chequea URL, credencial+scopes, versión, hooks y toolchain de deadcode."""
    ok = True
    try:
        cred = cfg.resolve(profile=profile, gateway_url=gateway_url)
    except CliError as exc:
        _fail(exc)
        return
    if cred is None:
        typer.secho("✗ sin gateway configurado → corré `focusyn init`", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    # 1. URL (público; con credencial el gateway enriquece la respuesta con los vaults)
    try:
        caps = check_url(cred)
        typer.secho(f"✓ gateway {cred.gateway_url} ({_caps_detail(caps)})", fg=typer.colors.GREEN)
    except CliError as exc:
        typer.secho(f"✗ gateway: {exc.message}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc

    # 2. credencial + scopes (whoami; degradado si el gateway no lo tiene aún)
    if not cred.has_secret():
        typer.secho("• credencial: ninguna (sólo acceso público)", fg=typer.colors.YELLOW)
    else:
        try:
            # session.client_for cablea el auto-refresh del JWT (un access expirado se renueva).
            with session.client_for(profile, gateway_url, need_secret=True) as client:
                who = client.whoami()
            scopes = ", ".join(who.get("scopes", [])) or "(sin scopes)"
            kind = who.get("kind", "")
            typer.secho(
                f"✓ credencial {cred.key_prefix()} ({kind})  scopes: {scopes}"
                if kind
                else f"✓ credencial {cred.key_prefix()}  scopes: {scopes}",
                fg=typer.colors.GREEN,
            )
        except CliError as exc:
            # 404 = el gateway no expone whoami todavía (Fase 3): degradar, no fallar.
            if "HTTP 404" in exc.message:
                typer.secho(
                    f"• credencial {cred.key_prefix()} (no puedo verificar scopes: el gateway "
                    "no expone /v1/auth/whoami todavía)",
                    fg=typer.colors.YELLOW,
                )
            else:
                typer.secho(f"✗ credencial: {exc.message}", fg=typer.colors.RED)
                ok = False

    # 3. versión
    warn = version_warning(caps)
    if warn:
        typer.secho(f"⚠ versión: {warn}", fg=typer.colors.YELLOW)
    else:
        typer.secho(f"✓ cliente {__version__} (compatible)", fg=typer.colors.GREEN)

    # 4. hooks
    installed = hooks_mod.current()
    if installed:
        evs = ", ".join(sorted({e for e, _ in installed}))
        typer.secho(f"✓ hooks de memory sync: {evs}", fg=typer.colors.GREEN)
        # Con hooks instalados, el sync necesita una key ingest usable — el JWT de `login` NO sirve.
        # Si falta, el hook fallaría EN SILENCIO en cada compactación: se avisa (no rompe doctor).
        if _has_usable_ingest_key(profile, gateway_url):
            typer.secho("  ✓ credencial ingest para el hook: presente", fg=typer.colors.GREEN)
        else:
            typer.secho(
                "  ⚠ sin API key 'ingest' usable para el hook (un JWT no sirve): el sync fallaría "
                "en silencio → `focusyn hooks install --emit-ingest-key`.",
                fg=typer.colors.YELLOW,
            )
    else:
        typer.secho(
            "• hooks de memory sync: no instalados → `focusyn hooks install`",
            fg=typer.colors.YELLOW,
        )

    # 5. toolchain de deadcode (informativo — deadcode marca 'omitido' lo que falte)
    tools = {t: shutil.which(t) for t in ("vulture", "go", "npx")}
    present = [t for t, p in tools.items() if p]
    missing = [t for t, p in tools.items() if not p]
    typer.echo(
        f"• deadcode: {'presentes ' + ', '.join(present) if present else 'sin toolchain'}"
        + (f" · faltan {', '.join(missing)}" if missing else "")
    )

    if not ok:
        raise typer.Exit(code=1)


# --------------------------------------------------------------------------- #
# version
# --------------------------------------------------------------------------- #


@app.command("version")
def version(
    profile: Annotated[str | None, typer.Option("--profile")] = None,
) -> None:
    """Versión del cliente (+ del gateway si hay uno configurado)."""
    typer.echo(f"focusyn-cli {__version__}")
    try:
        cred = cfg.resolve(profile=profile)
    except CliError as exc:
        # Una URL insegura configurada no se silencia: se dice, aunque `version` sea informativo.
        typer.secho(f"⚠ {exc.message}", fg=typer.colors.YELLOW, err=True)
        return
    if cred is None:
        return
    try:
        with GatewayClient(cred) as client:
            caps = client.capabilities()
    except CliError:
        return
    typer.echo(f"gateway {cred.gateway_url}  api {caps.get('api_version', '?')}")
    warn = version_warning(caps)
    if warn:
        typer.secho(f"⚠ {warn}", fg=typer.colors.YELLOW, err=True)


# --------------------------------------------------------------------------- #
# hooks
# --------------------------------------------------------------------------- #


def _store_ingest_key(key: str) -> Path:
    """Guarda la key ingest del hook en ``config.ingest_key`` (0600). Devuelve la ruta escrita.

    Vive FUERA de los perfiles: es una key de MÁQUINA para el hook, no tu identidad — así no pisa
    el JWT que dejó ``focusyn login`` ni tu api_key. La lee ``memory sync`` (``ingest=True``)."""
    config = cfg.load_config()
    config.ingest_key = key
    return cfg.save_config(config)


def _default_ingest_agent_name() -> str:
    """``memory-<hostname>`` saneado (simétrico a ``mcp-<hostname>`` de `mcp install`)."""
    return ("memory-" + mcp_mod.default_agent_name().removeprefix("mcp-"))[:64]


def _emit_ingest_key(
    profile: str | None,
    gateway_url: str | None,
    api_key: str | None,
    *,
    name: str,
    rate_limit: int,
    rotate: bool,
) -> str:
    """Emite (self-service, no-escalada) una API key scope ``ingest`` de máquina y la devuelve.

    Exige que TU credencial tenga ``ingest`` (o ``admin``): el gateway aplica no-escalada, así que
    pedir un scope que no tenés es un 403 — mejor interceptarlo con un mensaje accionable. Reusa el
    mismo ``_issue_key`` que ``mcp install`` (rota si el agente ya existe y se pasó rotate)."""
    with session.client_for(profile, gateway_url, api_key) as client:
        try:
            who = client.whoami()
        except CliError as exc:
            if "HTTP 404" in exc.message:
                raise CliError(
                    "Este gateway todavía no expone el self-service de keys "
                    "(`/v1/auth/whoami` y `POST /v1/agents`). Pedile al owner una key con scope "
                    "'ingest' y registrala con `focusyn hooks install --ingest-key <key>`.",
                    code=2,
                ) from exc
            raise
        mine = [str(s) for s in who.get("scopes", [])]
        if "admin" not in mine and "ingest" not in mine:
            raise CliError(
                f"Tu credencial ({who.get('principal', '?')}) no tiene el scope 'ingest' "
                f"(tiene: {', '.join(mine) or 'ninguno'}) → no podés emitir una key ingest "
                "(no-escalada). Pedísela al owner y registrala con "
                "`focusyn hooks install --ingest-key <key>`.",
                code=2,
            )
        key, _action = _issue_key(client, name, ["ingest"], rate_limit, rotate=rotate)
    return key


def _has_usable_ingest_key(profile: str | None, gateway_url: str | None) -> bool:
    """¿El hook hallará una key ingest? (local: env / config.ingest_key / perfil.api_key)."""
    try:
        cred = cfg.resolve(profile=profile, gateway_url=gateway_url, ingest=True)
    except CliError:
        return False
    return cred is not None and bool(cred.api_key)


@hooks_app.command("install")
def hooks_install(
    events: Annotated[
        str, typer.Option("--events", help="Eventos separados por coma (SessionEnd,PreCompact).")
    ] = "SessionEnd,PreCompact",
    ingest_key: Annotated[
        str | None,
        typer.Option(
            "--ingest-key",
            help="Guarda esta API key (scope ingest) para el hook. Inline queda en el historial; "
            "usá `--ingest-key -` para pegarla oculta.",
        ),
    ] = None,
    emit_ingest_key: Annotated[
        bool,
        typer.Option(
            "--emit-ingest-key",
            help="Emite una key de máquina scope ingest (self-service) y la guarda para el hook.",
        ),
    ] = False,
    name: Annotated[
        str | None,
        typer.Option("--name", help="agent_id de la key ingest (default: memory-<hostname>)."),
    ] = None,
    rotate: Annotated[
        bool, typer.Option("--rotate", help="Si el agente ingest ya existe: rota su key.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Muestra qué haría, sin escribir.")
    ] = False,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
    api_key: Annotated[str | None, typer.Option("--api-key", envvar="FOCUSYN_API_KEY")] = None,
) -> None:
    """Escribe los hooks en ~/.claude/settings.json SIN la key adentro (migra el legacy inline).

    El hook corre `focusyn memory sync`, que necesita una API key con scope 'ingest'. Un
    `focusyn login` deja un JWT, que NO sirve para el hook → conseguí la key con `--emit-ingest-key`
    (la emite y la guarda) o `--ingest-key <key>`. Sin una key usable, se avisa (el sync fallaría en
    silencio en cada compactación)."""
    evs = tuple(e.strip() for e in events.split(",") if e.strip())

    # 1. Conseguir/guardar la key ingest del hook, si se pidió.
    try:
        if ingest_key is not None:
            if ingest_key == "-":
                ingest_key = getpass.getpass("API key ingest a guardar (oculta): ").strip()
                if not ingest_key:
                    raise CliError("No ingresaste ninguna key.", code=2)
            if dry_run:
                typer.echo(f"  · guardaría la key ingest pasada ({ingest_key[:12]}…) en el config")
            else:
                path = _store_ingest_key(ingest_key)
                typer.secho(f"✓ key ingest guardada en {path} (0600)", fg=typer.colors.GREEN)
        elif emit_ingest_key:
            agent_name = name or _default_ingest_agent_name()
            if dry_run:
                typer.echo(
                    f"  · emitiría la key ingest del agente '{agent_name}' (scope ingest) "
                    "y la guardaría en el config"
                )
            else:
                key = _emit_ingest_key(
                    profile, gateway_url, api_key, name=agent_name, rate_limit=0, rotate=rotate
                )
                _store_ingest_key(key)
                typer.secho(
                    f"✓ key ingest emitida para '{agent_name}' y guardada en el config",
                    fg=typer.colors.GREEN,
                )
    except CliError as exc:
        _fail(exc)
        return

    # 2. Instalar los hooks (settings.json).
    try:
        result = hooks_mod.install(evs, dry_run=dry_run)
    except FileNotFoundError as exc:
        typer.secho(f"✗ {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    verb = "instalaría" if dry_run else "instalados"
    typer.secho(
        f"✓ hooks {verb}: {', '.join(result.events)}  (binario {result.binary})",
        fg=typer.colors.GREEN,
    )
    if result.removed_legacy:
        typer.echo(
            f"  · removidos {result.removed_legacy} handler(s) previo(s) "
            "(incluye el legacy con key inline)"
        )
    if result.backup_path:
        typer.echo(f"  · backup: {result.backup_path}")
    if dry_run:
        typer.echo(f"  · comando: {hooks_mod.build_command(result.binary, result.events[0])}")
        return

    typer.echo("  · si no surte efecto, abrí `/hooks` una vez o reiniciá la sesión.")

    # 3. Preflight: el hook no lleva la key inline → si no hay una key ingest resoluble, el sync
    #    fallaría EN SILENCIO en cada compactación (el hook es async y loguea a un archivo). Ruidoso
    #    acá vale más que callado allá.
    if not _has_usable_ingest_key(profile, gateway_url):
        typer.secho(
            "⚠ el hook corre `focusyn memory sync`, que necesita una API key con scope 'ingest', y "
            "no encuentro ninguna usable (ni FOCUSYN_INGEST_KEY, ni config.ingest_key, ni una "
            "api_key en el perfil — un JWT de `login` NO sirve). El sync fallaría en silencio.\n"
            "  → emití y guardá una: `focusyn hooks install --emit-ingest-key` (o `--ingest-key "
            "<key>` si ya tenés una).",
            fg=typer.colors.YELLOW,
            err=True,
        )


@hooks_app.command("status")
def hooks_status() -> None:
    """Muestra los hooks de memory sync instalados."""
    installed = hooks_mod.current()
    if not installed:
        typer.secho("• sin hooks de memory sync instalados", fg=typer.colors.YELLOW)
        return
    typer.secho(f"Hooks en {hooks_mod.settings_path()}:", bold=True)
    for event, command in installed:
        typer.echo(f"  {event}: {command}")


@hooks_app.command("uninstall")
def hooks_uninstall(
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Quita todos nuestros hooks de memory sync (backup + atómico)."""
    result = hooks_mod.uninstall(dry_run=dry_run)
    if not result.removed_legacy:
        typer.secho("• no había hooks de memory sync que quitar", fg=typer.colors.YELLOW)
        return
    verb = "quitaría" if dry_run else "quitados"
    typer.secho(f"✓ {result.removed_legacy} hook(s) {verb}", fg=typer.colors.GREEN)
    if result.backup_path:
        typer.echo(f"  · backup: {result.backup_path}")


# --------------------------------------------------------------------------- #
# mcp — emite la key de máquina y registra el MCP focusyn en Claude Code
# --------------------------------------------------------------------------- #


def _granted_scopes(client: GatewayClient, wanted: list[str]) -> list[str]:
    """Los scopes que el gateway REALMENTE va a otorgar: los pedidos ∩ los tuyos (admin: todos).

    Pedir de más no es un aviso, es un 403: el gateway aplica no-escalada. Mejor intersecar acá y
    decirlo, que fallar con un error que el usuario no puede accionar.
    """
    try:
        who = client.whoami()
    except CliError as exc:
        if "HTTP 404" in exc.message:
            raise CliError(
                "Este gateway todavía no expone el self-service de keys (`/v1/auth/whoami` y "
                "`POST /v1/agents`). Registrá el MCP con una key ya emitida: "
                "`focusyn mcp install --use-key <api-key>`.",
                code=2,
            ) from exc
        raise
    mine = [str(s) for s in who.get("scopes", [])]
    if "admin" in mine:  # admin es comodín: satisface cualquier scope
        return wanted
    granted = [s for s in wanted if s in mine]
    if "read" not in granted:
        raise CliError(
            f"Tu principal ({who.get('principal', '?')}) no tiene el scope 'read' "
            f"(tiene: {', '.join(mine) or 'ninguno'}). Sin 'read' el MCP no sirve de nada — "
            "pedile al owner una credencial con los scopes que necesitás.",
            code=2,
        )
    return granted


def _issue_key(
    client: GatewayClient, name: str, scopes: list[str], rate_limit: int, *, rotate: bool
) -> tuple[str, str]:
    """La API key de máquina: la del agente nuevo, o la rotada si ya existía. → (key, acción)."""
    agents = client.get("/v1/agents")
    existing = next(
        (a for a in agents.get("agents", []) if a.get("agent_id") == name), None
    ) if isinstance(agents, dict) else None

    if existing is not None:
        if not rotate:
            raise CliError(
                f"Ya existe un agente '{name}'. Para emitirle una key nueva y re-registrar el MCP: "
                "`focusyn mcp install --rotate` (la key vieja deja de valer). O usá otro --name.",
                code=2,
            )
        out = client.post(f"/v1/agents/{name}/rotate")
        return str(out["api_key"]), "rotada"

    out = client.post(
        "/v1/agents",
        json={"name": name, "scopes": scopes, "rate_limit_rpm": rate_limit},
    )
    return str(out["api_key"]), "emitida"


@mcp_app.command("install")
def mcp_install(
    name: Annotated[
        str | None,
        typer.Option("--name", help="agent_id de la key de máquina (default: mcp-<hostname>)."),
    ] = None,
    scopes: Annotated[
        str, typer.Option("--scopes", help="Scopes de la key; se intersecan con los tuyos.")
    ] = ",".join(mcp_mod.DEFAULT_SCOPES),
    rate_limit: Annotated[
        int, typer.Option("--rate-limit", help="Peticiones/min de la key (0 = ilimitado).")
    ] = 60,
    rotate: Annotated[
        bool,
        typer.Option("--rotate", help="Si el agente ya existe: rota su key y re-registra el MCP."),
    ] = False,
    use_key: Annotated[
        str | None,
        typer.Option(
            "--use-key",
            help="Registra con una key YA emitida (no emite ninguna). Inline queda en el "
            "historial del shell: usá `--use-key -` para pegarla oculta.",
        ),
    ] = None,
    server_name: Annotated[
        str, typer.Option("--server-name", help="Nombre del server en Claude Code.")
    ] = mcp_mod.DEFAULT_SERVER_NAME,
    claude_scope: Annotated[
        str, typer.Option("--claude-scope", help="user (todos los proyectos) | local | project.")
    ] = mcp_mod.DEFAULT_CLAUDE_SCOPE,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Muestra qué haría; no emite key ni toca Claude Code.")
    ] = False,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
    api_key: Annotated[str | None, typer.Option("--api-key", envvar="FOCUSYN_API_KEY")] = None,
) -> None:
    """Emite una API key de máquina y registra el MCP focusyn en Claude Code, de una.

    Autenticate primero (`focusyn login`, o una key con `init`): la key del MCP se emite acotada a
    un subconjunto de TUS scopes (no-escalada). Es una key por máquina, distinta de tu credencial
    personal → rotarla (`--rotate`) no te desloguea a vos.
    """
    wanted = [s.strip() for s in scopes.split(",") if s.strip()]
    agent_name = name or mcp_mod.default_agent_name()

    try:
        if use_key == "-":
            # Pegarla oculta: la key inline queda en el historial del shell; así, no.
            use_key = getpass.getpass("API key a registrar (oculta): ").strip()
            if not use_key:
                raise CliError("No ingresaste ninguna key.", code=2)
        cred = session.credential_for(
            profile, gateway_url, api_key, need_secret=use_key is None
        )
        url = mcp_mod.mcp_url(cred.gateway_url)

        if dry_run:
            typer.echo(f"MCP '{server_name}' → {url}  (scope Claude Code: {claude_scope})")
            if use_key:
                typer.echo(f"  key: la pasada en --use-key ({use_key[:12]}…)")
            else:
                typer.echo(
                    f"  key: emitiría el agente '{agent_name}' "
                    f"con scopes {','.join(wanted)} (∩ los tuyos)"
                )
            return

        key = use_key
        action = "reusada"
        if key is None:
            with session.client_for(profile, gateway_url, api_key) as client:
                granted = _granted_scopes(client, wanted)
                key, action = _issue_key(client, agent_name, granted, rate_limit, rotate=rotate)
            dropped = sorted(set(wanted) - set(granted))
            if dropped:
                typer.secho(
                    f"  ⚠ no tenés {', '.join(dropped)} → la key va sin esos scopes.",
                    fg=typer.colors.YELLOW,
                )
            typer.secho(
                f"✓ key {action} para '{agent_name}' (scopes: {', '.join(granted)})",
                fg=typer.colors.GREEN,
            )

        registered = mcp_mod.add(server_name, cred.gateway_url, key, claude_scope=claude_scope)
    except CliError as exc:
        _fail(exc)
        return

    typer.secho(f"✓ MCP '{server_name}' registrado → {registered}", fg=typer.colors.GREEN)
    typer.echo("  · reiniciá Claude Code (o `/mcp`) para que tome el server.")
    typer.echo("  · verificá con `focusyn mcp status`.")


@mcp_app.command("status")
def mcp_status(
    server_name: Annotated[str, typer.Option("--server-name")] = mcp_mod.DEFAULT_SERVER_NAME,
) -> None:
    """Muestra el MCP registrado en Claude Code y valida que su key siga viva contra el gateway."""
    try:
        reg = mcp_mod.get(server_name)
    except CliError as exc:
        _fail(exc)
        return
    if reg is None:
        typer.secho(
            f"• MCP '{server_name}': no registrado → `focusyn mcp install`", fg=typer.colors.YELLOW
        )
        return

    typer.secho(f"✓ MCP '{server_name}' → {reg.url}", fg=typer.colors.GREEN)
    typer.echo(f"  scope: {reg.scope_flag() or '?'}  ·  key: {reg.key_prefix()}")

    # Falso positivo de la F2: si la key registrada es el literal ${FOCUSYN_MCP_KEY} sin expandir,
    # Claude Code diría "Connected" pero toda tool daría 401. Se avisa en vez de "validarla" (401
    # confuso) — pasa con un header por env que no está definido en el proceso `claude`.
    if mcp_mod.looks_like_unexpanded_placeholder(reg.api_key):
        typer.secho(
            f"✗ la key registrada es un placeholder sin expandir ({reg.api_key}): el MCP figura "
            "'Connected' pero toda tool dará 401.\n"
            "  → definí esa variable en el entorno del proceso `claude`, o re-registrá con la key "
            "real (`focusyn mcp install`).",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)

    if not reg.api_key or not reg.url:
        return
    # La key del header es la verdad: validarla contra el gateway distingue "registrado" de "sirve".
    base = reg.url.removesuffix("/mcp/").removesuffix("/mcp")
    try:
        with GatewayClient(Credential(gateway_url=base, api_key=reg.api_key)) as client:
            who = client.whoami()
    except CliError as exc:
        if "HTTP 404" in exc.message:
            typer.secho(
                "  • no puedo verificar la key: el gateway no expone /v1/auth/whoami todavía.",
                fg=typer.colors.YELLOW,
            )
            return
        typer.secho(
            f"✗ la key registrada no sirve: {exc.message}\n"
            "  → `focusyn mcp install --rotate` emite una nueva y re-registra.",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1) from exc
    typer.secho(
        f"✓ key válida ({who.get('principal', '?')}, scopes: {', '.join(who.get('scopes', []))})",
        fg=typer.colors.GREEN,
    )


@mcp_app.command("uninstall")
def mcp_uninstall(
    server_name: Annotated[str, typer.Option("--server-name")] = mcp_mod.DEFAULT_SERVER_NAME,
    claude_scope: Annotated[str, typer.Option("--claude-scope")] = mcp_mod.DEFAULT_CLAUDE_SCOPE,
) -> None:
    """Desregistra el MCP de Claude Code. La key de máquina sigue viva (`focusyn agent disable`)."""
    try:
        removed = mcp_mod.remove(server_name, claude_scope=claude_scope)
    except CliError as exc:
        _fail(exc)
        return
    if not removed:
        typer.secho(
            f"• no había un MCP '{server_name}' en scope {claude_scope}", fg=typer.colors.YELLOW
        )
        return
    typer.secho(f"✓ MCP '{server_name}' desregistrado", fg=typer.colors.GREEN)
    typer.echo("  · la API key sigue activa: para revocarla, `focusyn agent disable <name>`.")


# --------------------------------------------------------------------------- #
# memory sync / status / resolve / forget
# --------------------------------------------------------------------------- #


def _ingest_credential(
    profile: str | None, gateway_url: str | None, api_key: str | None
) -> Credential:
    """Resuelve la credencial de scope ``ingest`` o aborta con un mensaje accionable.

    Modo ingest: la key sale de FOCUSYN_INGEST_KEY / config.ingest_key / perfil.api_key, NUNCA
    del JWT del perfil (el gateway rechaza el Bearer para ingest).
    """
    try:
        cred = cfg.resolve(profile=profile, gateway_url=gateway_url, api_key=api_key, ingest=True)
    except CliError as exc:
        _fail(exc)
        raise typer.Exit(code=2) from exc
    if cred is None:
        _fail(
            CliError(
                "No hay gateway configurado. Corré `focusyn init` (o pasá --gateway-url / "
                "FOCUSYN_GATEWAY_URL).",
                code=2,
            )
        )
        raise typer.Exit(code=2)
    if not cred.api_key:
        _fail(
            CliError(
                "memory sync necesita una API key con scope 'ingest'; un `focusyn login` guarda un "
                "JWT y el JWT NO sirve para el hook. Registrá una: "
                "`focusyn hooks install --emit-ingest-key` (la emite y la guarda) o "
                "`--ingest-key <key>`; o exportá FOCUSYN_INGEST_KEY."
            )
        )
        raise typer.Exit(code=2)
    return cred


def _select_projects(
    projects_root: Path, project: list[str] | None, *, quiet: bool = False
) -> list[MemoryProject]:
    """Proyectos a reconciliar. Un slug pedido explícitamente entra aunque no tenga ``memory/``.

    Esa asimetría es deliberada: sin ``--project`` sólo participan los que tienen memorias
    locales (un ``memory/`` vacío ya no significa nada), pero pedir un slug por nombre es
    intención suficiente para traerse del corpus lo que esta máquina todavía no tiene.
    """
    if project:
        return [project_for_slug(projects_root, slug) for slug in dict.fromkeys(project)]
    found = discover_projects(projects_root)
    if not found and not quiet:
        typer.secho("No hay proyectos con memorias locales.", fg=typer.colors.YELLOW)
    return found


def _print_conflicts(conflicts: list[PlanItem]) -> None:
    """Muestra los conflictos con la ruta y el porqué, más el comando que los cierra."""
    for item in conflicts:
        typer.secho(f"  ⚠ CONFLICTO {item.rel_path} — {item.reason}", fg=typer.colors.YELLOW)
    if conflicts:
        typer.echo(
            "    resolvé con: focusyn memory resolve --prefer-local|--prefer-remote <rel_path>"
        )


@memory_app.command("sync")
def memory_sync(
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    api_key: Annotated[
        str | None,
        typer.Option(
            "--api-key", envvar="FOCUSYN_INGEST_KEY", help="Override de la key (scope ingest)."
        ),
    ] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
    projects_root: Annotated[
        Path, typer.Option("--projects-root", help="Raíz de los proyectos de Claude Code.")
    ] = DEFAULT_PROJECTS_ROOT,
    project: Annotated[
        list[str] | None, typer.Option("--project", help="Limita a estos slugs (repetible).")
    ] = None,
    pull_only: Annotated[
        bool, typer.Option("--pull-only", help="Sólo descarga; no sube nada.")
    ] = False,
    push_only: Annotated[
        bool, typer.Option("--push-only", help="Sólo sube; no descarga nada.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Muestra el plan REAL (consulta el gateway).")
    ] = False,
    quiet: Annotated[
        bool, typer.Option("--quiet", help="Imprime sólo si hubo cambios o error (para el hook).")
    ] = False,
    lock_wait: Annotated[
        float, typer.Option("--lock-wait", help="Segundos a esperar si otro sync corre.")
    ] = LOCK_WAIT_S,
) -> None:
    """Reconcilia ``~/.claude/projects/<proj>/memory/*.md`` con el corpus, en ambos sentidos.

    Sube lo que cambió acá, descarga lo que cambió en otra máquina y **nunca borra**: si un
    archivo cambió de los dos lados, lo reporta como conflicto y no toca ninguno. Borrar del
    corpus es ``focusyn memory forget``.

    La credencial (scope ``ingest``) sale del perfil; --api-key/--gateway-url la sobrescriben.
    """
    projects = _select_projects(projects_root, project, quiet=quiet)
    if not projects:
        return
    cred = _ingest_credential(profile, gateway_url, api_key)
    try:
        # dry-run no escribe el journal: no espera detrás de un sync real.
        with contextlib.nullcontext() if dry_run else sync_lock(lock_wait):
            _memory_sync_locked(
                cred,
                projects,
                pull_only=pull_only,
                push_only=push_only,
                dry_run=dry_run,
                quiet=quiet,
            )
    except CliError as exc:
        _fail(exc)


def _memory_sync_locked(
    cred: Credential,
    projects: list[MemoryProject],
    *,
    pull_only: bool,
    push_only: bool,
    dry_run: bool,
    quiet: bool,
) -> None:
    up = down = same = err = 0
    conflicts: list[PlanItem] = []
    new_base: dict[str, str] = {}
    prefixes: list[str] = []
    assert cred.api_key is not None
    with MemorySyncClient(cred.gateway_url, cred.api_key) as client:
        base = load_journal(cred.gateway_url)
        for p in projects:
            try:
                plan, local, remote = plan_project(client, p, base)
                if pull_only:
                    plan = [i for i in plan if i.action is not Action.UPLOAD]
                if push_only:
                    plan = [i for i in plan if i.action is not Action.DOWNLOAD]
                if dry_run:
                    _report_plan(p.slug, plan, quiet=quiet)
                    conflicts.extend(i for i in plan if i.action is Action.CONFLICT)
                    up += sum(1 for i in plan if i.action is Action.UPLOAD)
                    down += sum(1 for i in plan if i.action is Action.DOWNLOAD)
                    same += sum(1 for i in plan if i.action is Action.NOOP)
                    continue
                result, base_delta = apply_plan(client, p, plan, local, remote, base)
            except httpx.HTTPStatusError as exc:
                typer.secho(
                    f"  ✗ {p.slug}: HTTP {exc.response.status_code} {exc.response.text[:200]}",
                    fg=typer.colors.RED,
                    err=True,
                )
                err += 1
                continue
            except (httpx.HTTPError, OSError, ValueError) as exc:
                typer.secho(f"  ✗ {p.slug}: {exc}", fg=typer.colors.RED, err=True)
                err += 1
                continue

            new_base.update(base_delta)
            prefixes.append(result.path_prefix)
            up += result.uploaded
            down += result.downloaded
            same += result.unchanged
            err += len(result.errors)
            conflicts.extend(result.conflicts)
            if not quiet or result.changed:
                _report_result(result)

    # Nunca en dry-run: una base escrita sin mover los archivos ocultaría el cambio.
    if not dry_run and prefixes:
        save_journal(cred.gateway_url, new_base, path_prefixes=prefixes)

    if not quiet or up or down or conflicts or err:
        verb = "se subirían/bajarían" if dry_run else "subidos/bajados"
        typer.echo(
            f"Total: {verb} {up}/{down} · sin cambios {same} · "
            f"conflictos {len(conflicts)} · errores {err}"
        )
    if conflicts:
        raise typer.Exit(code=3)  # ≠ error de transporte: hay algo que decidir
    if err:
        raise typer.Exit(code=1)


def _report_plan(slug: str, plan: list[PlanItem], *, quiet: bool) -> None:
    """Imprime el plan de un proyecto (modo --dry-run)."""
    moves = [i for i in plan if i.action is not Action.NOOP]
    if not moves and quiet:
        return
    typer.echo(f"  {slug}/  {len(plan)} docs · {len(moves)} movimientos")
    for item in moves:
        icon = {Action.UPLOAD: "↑", Action.DOWNLOAD: "↓", Action.CONFLICT: "⚠"}[item.action]
        color = typer.colors.YELLOW if item.action is Action.CONFLICT else None
        typer.secho(f"    {icon} {item.rel_path} — {item.reason}", fg=color)


def _report_result(result: ProjectSyncResult) -> None:
    """Imprime el resultado real de un proyecto."""
    typer.echo(
        f"  {result.slug}/  ↑{result.uploaded} ↓{result.downloaded} "
        f"={result.unchanged} ⚠{len(result.conflicts)}"
    )
    _print_conflicts(result.conflicts)
    for e in result.errors:
        typer.secho(f"    ✗ {e}", fg=typer.colors.RED, err=True)


@memory_app.command("status")
def memory_status(
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    api_key: Annotated[
        str | None, typer.Option("--api-key", envvar="FOCUSYN_INGEST_KEY")
    ] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = DEFAULT_PROJECTS_ROOT,
    project: Annotated[list[str] | None, typer.Option("--project")] = None,
) -> None:
    """Muestra las divergencias con el corpus sin tocar nada (ni disco ni gateway)."""
    projects = _select_projects(projects_root, project)
    if not projects:
        return
    cred = _ingest_credential(profile, gateway_url, api_key)
    assert cred.api_key is not None
    total = 0
    try:
        base = load_journal(cred.gateway_url)
    except CliError as exc:
        _fail(exc)
        return
    with MemorySyncClient(cred.gateway_url, cred.api_key) as client:
        for p in projects:
            plan, _, _ = plan_project(client, p, base)
            moves = [i for i in plan if i.action is not Action.NOOP]
            total += len(moves)
            _report_plan(p.slug, plan, quiet=True)
    if not total:
        typer.secho("Todo sincronizado.", fg=typer.colors.GREEN)


@memory_app.command(
    "resolve",
    # Los slugs de Claude Code derivan del path absoluto → SIEMPRE empiezan con '-'
    # ('-home-usuario-proyecto/MEMORY.md'), y click trata cualquier token que empiece con
    # '-' como una opción: sin esto, el caso NORMAL fallaba con "No such option: -h" y
    # había que acordarse del separador '--'. Las opciones conocidas se siguen parseando.
    context_settings={"ignore_unknown_options": True},
)
def memory_resolve(
    rel_path: Annotated[str, typer.Argument(help="Ruta del conflicto ('<slug>/<archivo>.md').")],
    prefer_local: Annotated[
        bool, typer.Option("--prefer-local", help="Gana tu copia: se sube al corpus.")
    ] = False,
    prefer_remote: Annotated[
        bool, typer.Option("--prefer-remote", help="Gana la del corpus: se escribe acá.")
    ] = False,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    api_key: Annotated[
        str | None, typer.Option("--api-key", envvar="FOCUSYN_INGEST_KEY")
    ] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = DEFAULT_PROJECTS_ROOT,
) -> None:
    """Resuelve UN conflicto eligiendo un lado. No fusiona: elegí, o editá el archivo a mano."""
    if prefer_local == prefer_remote:
        _fail(CliError("elegí exactamente uno: --prefer-local o --prefer-remote"))
        return
    slug = rel_path.split("/", 1)[0]
    if slug == rel_path:
        _fail(CliError(f"rel_path debe incluir el slug del proyecto: '<slug>/{rel_path}'"))
        return
    p = project_for_slug(projects_root, slug)
    cred = _ingest_credential(profile, gateway_url, api_key)
    try:
        with sync_lock():
            _resolve_locked(cred, p, rel_path, slug, prefer_local=prefer_local)
    except CliError as exc:
        _fail(exc)


def _resolve_locked(
    cred: Credential, p: MemoryProject, rel_path: str, slug: str, *, prefer_local: bool
) -> None:
    assert cred.api_key is not None
    with MemorySyncClient(cred.gateway_url, cred.api_key) as client:
        if prefer_local:
            contents = dict(collect_memory_docs(p))
            if rel_path not in contents:
                _fail(CliError(f"no existe localmente: {rel_path}"))
                return
            out = client.push([(rel_path, contents[rel_path])], path_prefix=f"{slug}/")
            if out.errors:
                _fail(CliError("; ".join(out.errors)))
                return
            resolved_hash = body_hash_of(contents[rel_path])
            typer.secho(f"✓ subida tu copia de {rel_path}", fg=typer.colors.GREEN)
        else:
            announced = client.remote_state(f"{slug}/").get(rel_path)
            docs, errors = client.fetch([rel_path])
            if errors or not docs:
                _fail(CliError(errors[0] if errors else f"no existe en el corpus: {rel_path}"))
                return
            write_memory_doc(p, rel_path, docs[0][1])
            # Como en apply_plan: con el índice viejo, la próxima corrida re-sube y re-indexa.
            resolved_hash = announced or body_hash_of(docs[0][1])
            typer.secho(f"✓ escrita la copia del corpus en {rel_path}", fg=typer.colors.GREEN)

    # Sembrar la base cierra el conflicto: sin esto, la próxima corrida volvería a verlo.
    save_journal(cred.gateway_url, {rel_path: resolved_hash}, path_prefixes=[])


@memory_app.command(
    "forget",
    # Igual que `resolve`: los rel_path empiezan con '-' (el slug), que click leería como
    # una opción. Ver el comentario de arriba.
    context_settings={"ignore_unknown_options": True},
)
def memory_forget(
    rel_paths: Annotated[list[str], typer.Argument(help="Rutas a borrar ('<slug>/<archivo>.md').")],
    # SIN alias corto a propósito: los rel_path empiezan con '-' y click parsea ese token
    # como un grupo de flags cortos, consumiendo las letras que coincidan. Con `-y` activo,
    # `-home-usuario-miproyecto/x.md` llegaba como `-home-usuario-miproecto/x.md` —el path
    # CORROMPIDO en silencio, apuntando a un borrado distinto del pedido.
    yes: Annotated[bool, typer.Option("--yes", help="No preguntar.")] = False,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    api_key: Annotated[
        str | None, typer.Option("--api-key", envvar="FOCUSYN_INGEST_KEY")
    ] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
) -> None:
    """Borra memorias del CORPUS (no de tu disco). Único camino de borrado: explícito.

    El sync jamás borra por su cuenta, así que una memoria que ya no querés compartir se
    retira acá. Idempotente: borrar algo ya ausente no es error.
    """
    bad = [p for p in rel_paths if "/" not in p]
    if bad:
        _fail(CliError(f"cada ruta debe incluir el slug del proyecto: {bad[:3]}"))
        return
    if not yes:
        typer.echo("Se borrarán del corpus (tu disco no se toca):")
        for p in rel_paths:
            typer.echo(f"  · {p}")
        if not typer.confirm("¿Confirmás?"):
            typer.echo("Cancelado.")
            return
    cred = _ingest_credential(profile, gateway_url, api_key)
    assert cred.api_key is not None
    with MemorySyncClient(cred.gateway_url, cred.api_key) as client:
        out = client.forget(rel_paths)
    if out.errors:
        for e in out.errors:
            typer.secho(f"  ✗ {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    typer.secho(f"✓ {out.deleted} borradas del corpus", fg=typer.colors.GREEN)


# --------------------------------------------------------------------------- #
# attachment upload
# --------------------------------------------------------------------------- #


@attachment_app.command("upload")
def attachment_upload(
    file: Annotated[
        Path,
        typer.Option(
            "--file", exists=True, dir_okay=False, readable=True, help="Binario LOCAL a subir."
        ),
    ],
    vault: Annotated[
        str, typer.Option("--vault", help="Vault destino (debe existir y ser escribible).")
    ],
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    api_key: Annotated[
        str | None,
        typer.Option("--api-key", envvar="FOCUSYN_APPLY_KEY", help="Override (scope apply)."),
    ] = None,
    gateway_url: Annotated[
        str | None, typer.Option("--gateway-url", envvar="FOCUSYN_GATEWAY_URL")
    ] = None,
    doc_id: Annotated[
        str | None, typer.Option("--doc-id", help="doc_id de la nota que lo referencia.")
    ] = None,
    alt: Annotated[
        str | None, typer.Option("--alt", help="Texto alternativo del contenido.")
    ] = None,
    content_type: Annotated[
        str | None, typer.Option("--content-type", help="MIME explícito.")
    ] = None,
) -> None:
    """Sube un binario LOCAL por streaming multipart y muestra su ``markdown_ref`` (scope apply)."""
    try:
        cred = _resolve(profile, gateway_url, api_key, need_secret=True)
    except CliError as exc:
        _fail(exc)
        return
    if not cred.api_key:
        _fail(CliError("attachment upload necesita una API key con scope 'apply'."))
        return

    try:
        with AttachmentUploadClient(cred.gateway_url, cred.api_key) as client:
            out = client.upload(file, vault, doc_id=doc_id, alt=alt, content_type=content_type)
    except httpx.HTTPStatusError as exc:
        typer.secho(
            f"✗ HTTP {exc.response.status_code} {exc.response.text[:200]}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1) from exc
    except (httpx.HTTPError, OSError, ValueError) as exc:
        typer.secho(f"✗ {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.secho(
        f"✓ {out.status}  file_id={out.file_id}  ({out.content_type}, {out.size_bytes} bytes)",
        fg=typer.colors.GREEN,
    )
    typer.echo(out.markdown_ref)
    for aviso in out.next_actions:
        typer.secho(f"⚠ {aviso}", fg=typer.colors.YELLOW, err=True)


# --------------------------------------------------------------------------- #
# deadcode (100% local — ni gateway ni BD ni red)
# --------------------------------------------------------------------------- #


def _deadcode_targets(repos: list[Path], workspace: Path | None) -> list[Path]:
    """Los repos a analizar, sin duplicados y en orden estable. Sin nada pedido: el cwd."""
    targets = list(repos)
    if workspace is not None:
        targets.extend(find_repos(workspace))
    if not targets:
        targets = [Path()]
    seen: set[Path] = set()
    unique: list[Path] = []
    for target in targets:
        resolved = target.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(target)
    return unique


def _deadcode_list(targets: list[Path], lang: str) -> None:
    """Qué se analizaría y qué está calibrado — sin correr un solo detector."""
    for target in targets:
        projects = select_projects(target, lang)
        if not projects:
            typer.secho(f"{target.name or target.resolve().name}: —", fg=typer.colors.YELLOW)
            continue
        detail = ", ".join(
            f"{p.label()} "
            f"{'✔ calibrado' if is_calibrated(p.root(target), p.lang) else '⚠ sin config'}"
            for p in projects
        )
        typer.echo(f"{target.name or target.resolve().name}: {detail}")


def _deadcode_render(report: RepoReport, *, header: bool) -> None:
    """Imprime los avisos y los candidatos de un repo (los paths, relativos a SU raíz)."""
    if header:
        typer.secho(f"\n── {report.name} ({report.path})", fg=typer.colors.BLUE, bold=True)
    for warning in report.result.warnings:
        typer.secho(f"  ⚠ {warning}", fg=typer.colors.YELLOW, err=True)
    for f in report.result.findings:
        typer.echo(f"{f.path}:{f.line}: {f.kind} '{f.symbol}' ({f.confidence}%)")


def _deadcode_summary(reports: list[RepoReport]) -> None:
    """El resumen del ecosistema: candidatos por repo y —sobre todo— cuáles NO se revisaron."""
    typer.secho(f"\nResumen ({len(reports)} repos):", bold=True)
    for report in reports:
        if not report.reviewed():
            omitted = ", ".join(p.label() for p in report.result.skipped)
            reason = f"omitidos: {omitted}" if omitted else report.result.warnings[0]
            typer.secho(f"  ✖ {report.name:<24} SIN REVISAR ({reason})", fg=typer.colors.RED)
            continue
        scanned = ", ".join(p.label() for p in report.result.analyzed)
        skipped = report.result.skipped
        tail = f" · omitidos: {', '.join(p.label() for p in skipped)}" if skipped else ""
        count = len(report.result.findings)
        color = typer.colors.CYAN if count else typer.colors.GREEN
        typer.secho(f"  ✔ {report.name:<24} {count:>4} candidatos · {scanned}{tail}", fg=color)


@app.command("deadcode")
def deadcode(
    repo: Annotated[
        list[Path] | None,
        typer.Option(
            "--repo",
            exists=True,
            file_okay=False,
            help="Repo a analizar; repetible (default: cwd).",
        ),
    ] = None,
    workspace: Annotated[
        Path | None,
        typer.Option(
            "--workspace",
            exists=True,
            file_okay=False,
            help="Analiza los repos git hijos de este dir.",
        ),
    ] = None,
    lang: Annotated[
        str, typer.Option("--lang", help="auto | python | go | ts ('auto' detecta por marcadores).")
    ] = "auto",
    json_out: Annotated[
        Path | None, typer.Option("--json", help="Vuelca el reporte a un JSON.")
    ] = None,
    all_kinds: Annotated[
        bool,
        typer.Option(
            "--all", help="Incluye variables/atributos (casi todo falso positivo en ORM)."
        ),
    ] = False,
    list_only: Annotated[
        bool, typer.Option("--list", help="Sólo lista repos/proyectos y si están calibrados.")
    ] = False,
) -> None:
    """Candidatos a dead code de uno o varios repos, con el detector NATIVO de cada lenguaje.

    No corre en el gateway ni usa el índice: analiza el **working tree local**. Con ``--workspace``
    barre los clones locales de ese directorio (ADR MEL-DEC-198). Devuelve **candidatos**: el
    veredicto es humano. No instala nada — si falta el toolchain, marca el proyecto 'omitido'.
    """
    targets = _deadcode_targets(list(repo or []), workspace)
    explicit_single = workspace is None and len(targets) == 1

    if list_only:
        _deadcode_list(targets, lang)
        return

    reports = scan_repos(targets, lang=lang, all_kinds=all_kinds, force_lang=explicit_single)
    multi = len(reports) > 1
    for report in reports:
        _deadcode_render(report, header=multi)

    reviewed = [r for r in reports if r.reviewed()]
    if not reviewed:
        typer.secho(
            "No se pudo analizar NINGÚN proyecto (ver los avisos): esto no es código limpio, "
            "es código sin revisar.",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)

    findings = sum(len(r.result.findings) for r in reports)
    if multi:
        _deadcode_summary(reports)
        unreviewed = len(reports) - len(reviewed)
        tail = f" {unreviewed} SIN REVISAR." if unreviewed else ""
        typer.secho(
            f"\n{findings} candidatos en {len(reviewed)} repos revisados.{tail} "
            "Son candidatos, no sentencias: leé cada símbolo antes de borrarlo.",
            fg=typer.colors.CYAN,
        )
    else:
        result = reports[0].result
        scanned = ", ".join(p.label() for p in result.analyzed)
        omitted = (
            f" Omitidos: {', '.join(p.label() for p in result.skipped)}." if result.skipped else ""
        )
        if not findings:
            typer.secho(f"Sin candidatos ({scanned}).{omitted}", fg=typer.colors.GREEN)
        else:
            plural = "candidato" if findings == 1 else "candidatos"
            typer.secho(
                f"\n{findings} {plural} ({scanned}).{omitted} "
                "Son candidatos, no sentencias: leé cada símbolo antes de borrarlo.",
                fg=typer.colors.CYAN,
            )

    if json_out is not None:
        to_json(reports, json_out)
        typer.echo(f"JSON → {json_out}")


# --------------------------------------------------------------------------- #
# help — la guía por tarea (`--help` sólo lista comandos en orden de registro)
# --------------------------------------------------------------------------- #

_GUIDE = """\
focusyn — el cliente del gateway. Todo va por HTTP; el gateway autoriza por tus scopes.

EMPEZAR DESDE CERO
  focusyn login                  autenticate con tu usuario de la web (JWT, se renueva solo)
  focusyn init                   o pegá una API key / un blob `focusyn-invite:` (--invite)
  focusyn mcp install            emite la key de máquina y registra el MCP en Claude Code
  focusyn hooks install --emit-ingest-key
                                 sincroniza tus memorias al corpus (emite y guarda la key
                                 ingest del hook; `login` deja un JWT, que el hook NO puede usar)
  focusyn doctor                 gateway + credencial + scopes + hooks + key ingest, en una pantalla

LEER
  read · list · search · ask · map        (search/ask son notas y ADR, no código:
                                           para código está el MCP `find_code`)
ESCRIBIR
  propose → apply                        proponer y commitear (el gateway es el único escritor)
  delete · link                          borrar · enlazar dos documentos
  feedback <query_id> up|down --rank N   votar un hit de find_code/find_notes

ADMINISTRAR (403 limpio si te falta el scope)
  vault · credential · agent · org · tenant · usage

LOCAL (no toca el gateway)
  deadcode                       candidatos a dead code con el detector nativo de cada lenguaje

Ayuda de cualquier comando:  focusyn help <comando> [subcomando]   (o `focusyn <comando> --help`)
"""


@app.command(
    "help",
    context_settings={"ignore_unknown_options": True},
)
def help_cmd(
    command: Annotated[
        list[str] | None,
        typer.Argument(help="Comando (y subcomando) del que querés la ayuda. Vacío: la guía."),
    ] = None,
) -> None:
    """La guía por tarea, o la ayuda de un comando concreto (`focusyn help mcp install`)."""
    root = get_command(app)
    if not command:
        typer.echo(_GUIDE)
        return

    # El árbol se navega por PROTOCOLO (`get_command`/`list_commands`/`context_class`), no por
    # `isinstance(..., click.Group)` ni `click.Context(...)`: typer >=0.26 VENDORIZA click
    # (`typer._click`), así que el TyperGroup que devuelve `get_command()` no es instancia del
    # `click.Group` importable y su `get_help()` exige el Context de SU dialecto. Con isinstance,
    # `focusyn help mcp install` moría con "no es un comando" en cualquier instalación fresca
    # (typer sin techo de versión). `context_class` sale del propio comando → sirve con el click
    # vendorizado o con el externo.
    ctx: Any = root.context_class(root, info_name="focusyn")
    current: Any = root
    for token in command:
        group = current if hasattr(current, "get_command") else None
        sub = group.get_command(ctx, token) if group else None
        if sub is None:
            known = ", ".join(sorted(group.list_commands(ctx))) if group else ""
            typer.secho(
                f"✗ '{token}' no es un comando de `{ctx.info_name}`."
                + (f" Hay: {known}." if known else ""),
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=2)
        ctx = sub.context_class(sub, info_name=f"{ctx.info_name} {token}", parent=ctx)
        current = sub
    typer.echo(current.get_help(ctx))


if __name__ == "__main__":
    app()
