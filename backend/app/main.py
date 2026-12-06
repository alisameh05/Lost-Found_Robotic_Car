import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from dataclasses import replace
from time import monotonic, perf_counter

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from PIL import Image

from .ble_link import open_selected_ble
from .ble_terminal_link import BleTerminalCommandLink, OpenTerminalTransport, ble_terminal_opener
from .camera_link import CameraLink, Exchange, open_http_exchange
from .config import Config
from .control import LeaseFailure, LeaseRejected, Revocation, parse_lease
from .controller import Controller, open_windows_controller
from .device_startup import CommandInterface, DeviceProbe, RobotPath, load_device_startup
from .esp32_http_camera import Esp32HttpCameraLink, parse_robot_camera_url
from .http import (
    API_PREFIX,
    CLIENT_ROUTES,
    HEADER_LIMIT,
    LEASE_ROUTES,
    LIST_QUERIES,
    RECORDS_ROUTES,
    RETENTION_ROUTES,
    SEARCH_ROUTES,
    HttpError,
    authorize_address,
    authorize_capability,
    authorize_client,
    header,
    invalid_query,
    parse_query,
    preflight,
    require_empty_body,
    route_path,
)
from .owner import own_data_root
from .realtime import CHANNELS, Channel, ticket_request
from .registration_input import NAME_LIMIT, normalize_name, parse_registration
from .retention_input import parse_retention
from .runtime import PageError, RecordsRuntime
from .search_input import parse_emergency, parse_search
from .serial_link import OpenTransport, SerialCommandLink, Transport, open_selected
from .simulation import (
    BLE_TERMINAL_CAMERA_PROFILE_NAME,
    BLE_TERMINAL_PROFILE_NAME,
    LOCAL_CONTROLLER_PROFILE_NAME,
    LOCAL_GESTURES_PROFILE_NAME,
    LOCAL_VISION_PROFILE_NAME,
    PHASE_06_PROFILE_NAME,
    IncompatibleProfile,
    Simulation,
    load_simulation,
)
from .storage import RecordsStorage, storage_unavailable
from .webcam import (
    ReadFrame,
    Webcam,
    encode_preview,
    open_hand_landmarker,
    open_windows_camera,
    resolve_default_windows_camera,
    warmup_native_imports,
)

PAGE_ERRORS = {
    "cursor_expired": (400, "CURSOR_EXPIRED", "Refresh the first page.", False),
    "scope_mismatch": (400, "CURSOR_INVALID", "Refresh the first page or use the original page context.", False),
    "capacity": (503, "CAPACITY_REACHED", "Page capacity reached. Retry after pending reads complete.", True),
    "client_expired": (403, "CLIENT_INVALID", "Reconnect to obtain a current page identity.", False),
}

LEASE_ERRORS: dict[LeaseFailure, tuple[int, str, bool]] = {
    "CLIENT_INVALID": (403, "Reconnect to obtain a current page identity.", False),
    "LEASE_EXPIRED": (403, "The control lease is no longer current.", False),
    "LEASE_REQUIRED": (403, "Release requires the current private control lease.", False),
    "LEASE_OWNED": (403, "Control is already held.", False),
    "OWNERSHIP_MISMATCH": (409, "The active search changed.", False),
    "REQUEST_ID_CONFLICT": (409, "This runtime request ID was already used.", False),
    "INVALID_TRANSITION": (409, "Confirm takeover to acquire available control.", False),
    "NOT_READY": (503, "Synchronize the current search workspace and try again.", True),
    "CAPACITY_REACHED": (503, "Control request capacity reached. Restart the disarmed service.", False),
    "COUNTER_EXHAUSTED": (503, "Restart the disarmed service before acquiring again.", False),
    "STORAGE_UNAVAILABLE": (503, "Control was released. The active search pause could not be saved.", False),
}


def validate_objects_query(query: dict[str, str]) -> None:
    name = normalize_name(query.get("name", ""))
    if len(name) > NAME_LIMIT:
        raise invalid_query("OUT_OF_RANGE", "/query/name")
    query["name"] = name
    if "status" in query and query["status"] not in ("Lost", "Found"):
        raise invalid_query("INVALID_VALUE", "/query/status")


def validate_page_limit(query: dict[str, str]) -> None:
    if "limit" in query:
        limit = query["limit"]
        if not limit.isascii() or not limit.isdecimal():
            raise invalid_query("INVALID_TYPE", "/query/limit")
        significant = limit.lstrip("0")
        if not significant or len(significant) > 3 or int(significant) > 100:
            raise invalid_query("OUT_OF_RANGE", "/query/limit")
        query["limit"] = significant


def _ignore_invalidation(_: str, __: Channel) -> None:
    pass


def _ignore_revocation(_: Revocation) -> None:
    pass


def create_app(
    config: Config, *, held_owner: bool = False, storage: RecordsStorage | None = None,
    simulation: Simulation | None = None, on_channel_invalidated: Callable[[str, Channel], None] = _ignore_invalidation,
    on_control_revoked: Callable[[Revocation], None] = _ignore_revocation, webcam: Webcam | None = None,
    controller: Controller | None = None, device_probes: Mapping[RobotPath, DeviceProbe] | None = None,
    command_transport: OpenTransport | None = None, camera_exchange: Exchange | None = None,
    capability: str | None = None, ble_terminal_transport: OpenTerminalTransport | None = None,
    robot_camera: Esp32HttpCameraLink | None = None,
) -> FastAPI:
    unavailable_code = "NOT_READY"
    device = None
    ble_terminal = config.backend_mode == "ble_terminal"
    if config.backend_mode == "device":
        # Device mode takes precedence over any stale fixture environment settings or injection.
        simulation = None
        device = load_device_startup(config.data_root, device_probes or {})
        unavailable_code = device.profile_cause
    elif simulation is None:
        selection: str | None
        if ble_terminal:
            selection = (
                BLE_TERMINAL_CAMERA_PROFILE_NAME
                if (config.robot_camera_url is not None or robot_camera is not None)
                else BLE_TERMINAL_PROFILE_NAME
            )
        else:
            selection = config.simulation_profile
        try:
            simulation = load_simulation(selection, config.recorded_robot_jpeg)
        except IncompatibleProfile:
            unavailable_code = "PROTOCOL_UNSUPPORTED"
        except (OSError, ValueError, KeyError, Image.DecompressionBombError):
            # Records/diagnostics remain available if fixture evidence could not be validated.
            pass

    profile = device.profile if device else simulation.profile if simulation else None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owner: AbstractContextManager[None] = nullcontext() if held_owner else own_data_root(config.data_root)
        with owner:
            # Device acquisition and observation age use a shared high-resolution host clock.
            clock = (
                perf_counter
                if (device and (device.camera or device.proximity_minimum is not None))
                or (ble_terminal and (config.robot_camera_url is not None or robot_camera is not None))
                else monotonic
            )
            runtime = RecordsRuntime(storage or RecordsStorage(config.data_root, monotonic=clock))
            if capability is not None:
                runtime.capability = capability
            app.state.runtime = runtime
            command: SerialCommandLink | BleTerminalCommandLink | None = None
            active_simulation = simulation
            if device and device.command and profile:
                selected = device.command
                ack_deadline = profile.bound("command_ack_deadline_ms") / 1000
                open_command: Callable[[CommandInterface, float], AbstractContextManager[Transport]]
                open_command = open_selected_ble if selected.interface.transport == "ble_gatt" else open_selected
                command = SerialCommandLink(
                    profile, selected.build_id, command_transport or (
                        lambda: open_command(selected.interface, ack_deadline)
                    ), runtime.storage.monotonic, proximity_minimum=device.proximity_minimum,
                )
            elif ble_terminal and active_simulation is not None and profile:
                command = BleTerminalCommandLink(
                    ble_terminal_transport or ble_terminal_opener(
                        config.ble_terminal_address, config.ble_terminal_name,
                    ),
                    clock=runtime.storage.monotonic,
                    renew_interval=profile.bound("command_renewal_interval_ms") / 1000,
                    advisory_max_mm=profile.bound("proximity_max_distance_mm"),
                )
                active_simulation = replace(active_simulation, command_sink=command)
            realtime = runtime.enable_realtime(
                active_simulation, unavailable_code, on_channel_invalidated, on_control_revoked,
                device=device, command=command if isinstance(command, SerialCommandLink) else None,
            )
            if profile:
                fixture = config.simulation_profile if active_simulation else None
                webcam_identity = device.webcam_identity if device else config.webcam_device_path
                controller_identity = device.controller_identity if device else config.controller_serial
                if ((device or ble_terminal) and config.yoloe_assets is not None) or fixture in (
                    LOCAL_VISION_PROFILE_NAME, PHASE_06_PROFILE_NAME,
                ):
                    realtime.configure_local_vision(config.yoloe_assets, config.data_root / "vision", runtime.match_prompt)
                if (
                    ble_terminal
                    or (device and (webcam_identity is not None or webcam is not None))
                    or fixture in (LOCAL_GESTURES_PROFILE_NAME, PHASE_06_PROFILE_NAME)
                ):
                    cached_webcam_path: str | None = None

                    @contextmanager
                    def open_webcam() -> Iterator[ReadFrame]:
                        nonlocal cached_webcam_path
                        path = (
                            (cached_webcam_path or resolve_default_windows_camera(webcam_identity))
                            if ble_terminal
                            else webcam_identity
                        )
                        try:
                            with open_windows_camera(path) as read:
                                if ble_terminal and path is not None:
                                    cached_webcam_path = path
                                yield read
                        except OSError:
                            if ble_terminal and cached_webcam_path is not None and webcam_identity is None:
                                cached_webcam_path = None
                            raise

                    if webcam is None:
                        warmup_native_imports()
                    realtime.webcam = webcam or Webcam(
                        profile,
                        open_webcam,
                        lambda: open_hand_landmarker(config.gesture_assets), encode_preview, clock=runtime.storage.monotonic,
                    )
                if (
                    ble_terminal
                    or (device and (controller_identity is not None or controller is not None))
                    or fixture in (LOCAL_CONTROLLER_PROFILE_NAME, PHASE_06_PROFILE_NAME)
                ):
                    deadline = (
                        active_simulation.controller_deadline_seconds if active_simulation
                        else profile.bound("input_sample_deadline_ms") / 1000
                    )
                    realtime.controller = controller or Controller(
                        controller_identity,
                        deadline,
                        lambda: open_windows_controller(controller_identity, allow_bluetooth=ble_terminal),
                        clock=runtime.storage.monotonic,
                        auto_select=ble_terminal and controller_identity is None,
                        allow_bluetooth=ble_terminal,
                    )
            startup = asyncio.create_task(runtime.initialize())
            tasks: tuple[asyncio.Task[None], ...] = ()
            if active_simulation:
                tasks = (
                    asyncio.create_task(realtime.capture()), asyncio.create_task(realtime.maintain_projection()),
                    asyncio.create_task(realtime.maintain_control()),
                    asyncio.create_task(runtime.maintain_safety_storage(realtime)),
                )
            elif profile:
                tasks = (asyncio.create_task(realtime.maintain_projection()),
                         asyncio.create_task(realtime.maintain_control()),
                         asyncio.create_task(runtime.maintain_safety_storage(realtime)))
            if profile:
                tasks += (asyncio.create_task(realtime.maintain_proximity()),)
            if device and device.camera and profile:
                camera = device.camera
                exchange = camera_exchange or open_http_exchange(
                    camera.interface.address, camera.interface.port, camera.token,
                    profile.bound("max_header_bytes"), runtime.storage.monotonic, runtime.storage.clock,
                )
                link = CameraLink(profile, camera.build_id, exchange, runtime.storage.monotonic)
                tasks += (asyncio.create_task(realtime.maintain_camera(link)),)
            elif ble_terminal and profile and (config.robot_camera_url is not None or robot_camera is not None):
                http_camera = robot_camera or Esp32HttpCameraLink(
                    profile,
                    parse_robot_camera_url(config.robot_camera_url or ""),
                    runtime.storage.monotonic,
                    runtime.storage.clock,
                )
                tasks += (asyncio.create_task(realtime.maintain_http_camera(http_camera)),)
            if command:
                command.start()
            if realtime.local_vision:
                tasks += (asyncio.create_task(realtime.maintain_local_vision()),
                          asyncio.create_task(realtime.maintain_continuity()))
            elif active_simulation and active_simulation.inference:
                tasks += (asyncio.create_task(realtime.maintain_inference()),)
            if realtime.webcam:
                realtime.webcam.start()
                tasks += (asyncio.create_task(realtime.maintain_webcam()),)
            if realtime.controller:
                realtime.controller.start()
                tasks += (asyncio.create_task(realtime.maintain_controller()),)
            try:
                yield
            finally:
                # Keep ownership until startup and admitted registrations have finished.
                try:
                    runtime.begin_shutdown()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    close_results = await asyncio.gather(
                        *(asyncio.to_thread(adapter.close)
                          for adapter in (command, realtime.webcam, realtime.controller) if adapter is not None),
                        return_exceptions=True,
                    )
                    for result in close_results:
                        if isinstance(result, BaseException):
                            raise result
                finally:
                    try:
                        await startup
                    finally:
                        try:
                            await runtime.stop()
                        finally:
                            await asyncio.to_thread(runtime.storage.close)
        app.state.shutdown_complete = True

    app = FastAPI(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False,
    )

    app.state.socket_message_limit = profile.bound("max_client_message_bytes") if profile else 4096
    app.state.shutdown_complete = False

    @app.middleware("http")
    async def protect(request: Request, next_route: Callable[[Request], Awaitable[Response]]) -> Response:
        options = request.method == "OPTIONS"
        origin_authorized = False
        try:
            if sum(len(key) + len(value) + 4 for key, value in request.scope["headers"]) > HEADER_LIMIT:
                raise HttpError(413, "PAYLOAD_TOO_LARGE", "The request headers exceed the supported size.")
            path = route_path(request)
            authorize_address(request, config, options or path == "/bootstrap")
            origin_authorized = request.headers.get("origin") == config.origin
            if options:
                allowed = LIST_QUERIES.get(path, ()) if request.headers.get("access-control-request-method") == "GET" else ()
                parse_query(request.scope["query_string"], allowed)
                await require_empty_body(request)
                response = preflight(request, path)
            else:
                runtime: RecordsRuntime = request.app.state.runtime
                if path != "/bootstrap" or request.method != "GET":
                    authorize_capability(request, runtime)
                if request.method not in RECORDS_ROUTES.get(path, ()):
                    raise HttpError(404, "NOT_FOUND", "The requested operation is unavailable.")
                registering = path == "/objects" and request.method == "POST"
                if path == "/settings/retention":
                    if not header(request, "x-app-client-id", 403, "CLIENT_INVALID"):
                        raise HttpError(403, "CLIENT_INVALID", "Provide a page identity for the retention request.")
                elif registering:
                    header(request, "x-app-client-id", 403, "CLIENT_INVALID")
                elif path != "/bootstrap" and path not in LEASE_ROUTES | SEARCH_ROUTES:
                    authorize_client(request, runtime, required=path in CLIENT_ROUTES)
                allowed = LIST_QUERIES.get(path, ()) if not registering else ()
                query = {} if path == "/emergency-stop" else parse_query(request.scope["query_string"], allowed)
                if not registering and path not in RETENTION_ROUTES | LEASE_ROUTES | SEARCH_ROUTES | {"/websocket-tickets"}:
                    await require_empty_body(request)
                if path == "/objects" and not registering:
                    validate_objects_query(query)
                if allowed:
                    validate_page_limit(query)
                    request.state.page_query = query
                response = await next_route(request)
        except HttpError as exc:
            response = exc.response()
        except (OSError, sqlite3.Error):
            response = storage_unavailable().response()
        except Exception:
            response = HttpError(500, "INTERNAL_ERROR", "The records service could not complete the request.").response()
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = (
            "Origin, Access-Control-Request-Method, Access-Control-Request-Headers" if options else "Origin"
        )
        if origin_authorized:
            response.headers["Access-Control-Allow-Origin"] = config.origin
            if "Location" in response.headers:
                response.headers["Access-Control-Expose-Headers"] = "Location"
            elif path == "/media/{id}" and response.status_code == 200:
                response.headers["Access-Control-Expose-Headers"] = "X-Content-Type-Options, Accept-Ranges"
        return response

    @app.get(API_PREFIX + "/bootstrap")
    async def bootstrap(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        context = runtime.bootstrap()
        if context is None:
            return HttpError(503, "CAPACITY_REACHED", "Page capacity reached. Retry after a client expires.", True).response()
        return JSONResponse(context)

    @app.post(API_PREFIX + "/websocket-tickets")
    async def websocket_ticket(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        assert runtime.realtime is not None
        return JSONResponse(await ticket_request(request, runtime.realtime))

    @app.post(API_PREFIX + "/control-lease")
    @app.post(API_PREFIX + "/control-lease/release")
    async def control_lease(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        assert runtime.realtime is not None
        parsed = await parse_lease(request, release=route_path(request) == "/control-lease/release")
        try:
            outcome = await runtime.realtime.change_lease(parsed)
            assert runtime.sessions is not None
            job = runtime.sessions.release_results.get(parsed.request_id)
            if job is None:
                return JSONResponse(outcome)
            await runtime.sessions.wait_for_save(job)
            snapshot = await runtime.realtime.snapshot(parsed.client)
            if snapshot is not None:
                outcome["snapshot"] = snapshot
            persistence = job.persistence
            if persistence == "Failed":
                assert job.error is not None
                return JSONResponse({
                    **job.error, "permission_revoked": True,
                    **({"snapshot": snapshot} if snapshot is not None else {}),
                }, status_code=503)
            return JSONResponse(outcome, status_code=202 if persistence == "Pending" else 200)
        except LeaseRejected as failure:
            status, message, retryable = LEASE_ERRORS[failure.reason]
            error = HttpError(status, failure.reason, message, retryable)
            details: dict[str, object] = {}
            if failure.permission_revoked:
                details["permission_revoked"] = True
            if failure.snapshot is not None:
                details["snapshot"] = failure.snapshot
            return error.response(**details)

    @app.post(API_PREFIX + "/sessions")
    @app.post(API_PREFIX + "/sessions/{id}/actions")
    async def change_session(request: Request) -> Response:
        runtime: RecordsRuntime = request.app.state.runtime
        assert runtime.sessions is not None
        parsed = await parse_search(request, request.path_params.get("id"))
        receipt = await runtime.sessions.action(parsed)
        return Response(receipt.body, status_code=receipt.status, media_type="application/json",
                        headers={"Location": receipt.location} if receipt.location else None)

    @app.post(API_PREFIX + "/emergency-stop")
    async def emergency_stop(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        assert runtime.sessions is not None
        session = runtime.sessions.emergency_revoke()
        try:
            parse_query(request.scope["query_string"], ())
            request_id, client = await parse_emergency(request)
            status, body = await runtime.sessions.emergency(request_id, client, session)
            return JSONResponse(body, status_code=status)
        except HttpError as error:
            return error.response(permission_revoked=True)
        except (OSError, sqlite3.Error):
            return storage_unavailable().response(permission_revoked=True)

    @app.websocket(API_PREFIX + "/events")
    @app.websocket(API_PREFIX + "/video/robot")
    @app.websocket(API_PREFIX + "/video/webcam")
    async def realtime_channel(socket: WebSocket) -> None:
        runtime: RecordsRuntime = socket.app.state.runtime
        assert runtime.realtime is not None
        path = socket.scope["path"].removeprefix(API_PREFIX)
        await runtime.realtime.serve(socket, CHANNELS[path], config)

    @app.get(API_PREFIX + "/health")
    async def health(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        storage = await runtime.inspect()
        return JSONResponse(runtime.health(storage), status_code=200 if storage and not storage.problem else 503)

    @app.get(API_PREFIX + "/objects")
    @app.get(API_PREFIX + "/objects/{id}/sessions")
    @app.get(API_PREFIX + "/sessions/{id}/matches")
    async def records_page(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        runtime.check_started()
        try:
            page = await runtime.page(
                route_path(request), request.headers["x-app-client-id"],
                request.state.page_query, request.path_params.get("id"),
            )
        except PageError as error:
            raise HttpError(*PAGE_ERRORS[error.reason]) from error
        return JSONResponse(page)

    @app.post(API_PREFIX + "/objects")
    async def register(request: Request) -> Response:
        runtime: RecordsRuntime = request.app.state.runtime
        registration = await parse_registration(request)
        receipt = await runtime.register(registration, lambda: authorize_client(request, runtime, required=True))
        return Response(receipt.body, status_code=receipt.status, media_type="application/json",
                        headers={"Location": receipt.location} if receipt.location else None)

    @app.get(API_PREFIX + "/objects/{id}")
    async def object_details(request: Request, id: str) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        runtime.check_started()
        return JSONResponse(await asyncio.to_thread(runtime.storage.read_object, id, runtime.preparing()))

    @app.get(API_PREFIX + "/sessions/{id}")
    async def session_details(request: Request, id: str) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        runtime.check_started()
        return JSONResponse(await asyncio.to_thread(runtime.storage.read_session, id, runtime.preparing()))

    @app.get(API_PREFIX + "/media/{id}")
    async def protected_media(request: Request, id: str) -> Response:
        runtime: RecordsRuntime = request.app.state.runtime
        runtime.check_started()
        kind, data = await asyncio.to_thread(runtime.storage.read_media, id, runtime.preparing())
        return Response(data, media_type=kind, headers={"X-Content-Type-Options": "nosniff", "Accept-Ranges": "none"})

    @app.get(API_PREFIX + "/settings")
    @app.get(API_PREFIX + "/snapshot")
    async def records(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        storage = await runtime.inspect()
        if storage is None:
            return HttpError(503, "INITIALIZING", "Checking records storage. Retry when initialization finishes.", True).response()
        if storage.problem or storage.settings is None:
            error = HttpError(503, "STORAGE_UNAVAILABLE", storage.problem or "Records storage is unavailable.", True)
            if storage.cleanup_pending and storage.settings:
                state = (await runtime.realtime.snapshot(request.headers.get("x-app-client-id"))
                         if runtime.realtime and runtime.realtime.profile else await runtime.snapshot(storage))
                if state is not None:
                    return error.response(snapshot=state)
            return error.response()
        if request.scope["path"] == API_PREFIX + "/settings":
            return JSONResponse(storage.settings)
        if runtime.realtime and runtime.realtime.profile:
            snapshot = await runtime.realtime.snapshot(request.headers["x-app-client-id"])
            if snapshot is None:
                return HttpError(503, "NOT_READY", "The current snapshot is unavailable. Retry shortly.", True).response()
            return JSONResponse(snapshot)
        return JSONResponse(await runtime.snapshot(storage))

    @app.post(API_PREFIX + "/settings/retention-preview")
    async def retention_preview(request: Request) -> JSONResponse:
        runtime: RecordsRuntime = request.app.state.runtime
        proposal, _ = await parse_retention(request, commit=False)
        return JSONResponse(await runtime.preview_retention(request.headers["x-app-client-id"], proposal))

    @app.put(API_PREFIX + "/settings/retention")
    async def retention_commit(request: Request) -> Response:
        runtime: RecordsRuntime = request.app.state.runtime
        _, change = await parse_retention(request, commit=True)
        assert change is not None
        receipt = await runtime.commit_retention(
            request.headers["x-app-client-id"], change, lambda: authorize_client(request, runtime, required=True),
        )
        return Response(receipt.body, status_code=receipt.status, media_type="application/json")

    return app
