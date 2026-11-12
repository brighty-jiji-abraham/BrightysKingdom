"""
Flask application factory with debug middleware
"""

from flask import Flask, request, g
from flask_cors import CORS
from proxy_server.config.settings import Config
from proxy_server.routes.proxy_routes import proxy_bp
from proxy_server.routes.admin import admin_bp
from proxy_server.services.monitoring import MonitoringService
from proxy_server.services.health import HealthService
from proxy_server.services.request_log import request_log, match_route, redact_path, client_of
from proxy_server.middleware.auth import api_key_manager
from proxy_server.utils.logger import get_logger
import atexit
import time

logger = get_logger(__name__)

def create_app(config_class=Config):
    """Create and configure Flask application with debug middleware"""
    app = Flask(__name__)
    app.config.from_object(config_class)

    # Initialize CORS with more permissive settings for debugging
    CORS(app, 
         origins=['*'],
         allow_headers=['*'],
         methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'],
         supports_credentials=True)

    # Add debug middleware
    @app.before_request
    def before_request():
        """Log every incoming request"""
        g.start_time = time.time()
        
        # Log detailed request information
        logger.info('🔍' + '='*50)
        logger.info('🔍 INCOMING REQUEST DEBUG')
        logger.info('🔍' + '='*50)
        logger.info(f'🔍 Method: {request.method}')
        logger.info(f'🔍 URL: {request.url}')
        logger.info(f'🔍 Path: {request.path}')
        logger.info(f'🔍 Remote Address: {request.remote_addr}')
        logger.info(f'🔍 User Agent: {request.headers.get("User-Agent", "Unknown")}')
        logger.info(f'🔍 Headers: {dict(request.headers)}')
        
        # Check for WebSocket upgrade
        is_websocket = (
            request.headers.get('Upgrade', '').lower() == 'websocket' and
            'upgrade' in request.headers.get('Connection', '').lower()
        )
        logger.info(f'🔍 Is WebSocket Upgrade: {is_websocket}')
        
        # Check for Socket.IO specific patterns
        is_socketio = '/socket.io/' in request.path or request.path.endswith('/socket.io')
        logger.info(f'🔍 Is Socket.IO Request: {is_socketio}')
        
        if request.query_string:
            logger.info(f'🔍 Query String: {request.query_string.decode()}')
        
        logger.info('🔍' + '='*50)

        content_length = request.environ.get('CONTENT_LENGTH')
        if content_length and int(content_length) > 100 * 1024 * 1024:  # 100MB+
            logger.info(f"🔍 Large request detected: {content_length} bytes")

    @app.after_request
    def after_request(response):
        """Log response information"""
        duration = time.time() - g.get('start_time', time.time())
        
        logger.info('🔍 RESPONSE DEBUG')
        logger.info(f'🔍 Status: {response.status_code}')
        logger.info(f'🔍 Duration: {duration:.3f}s')
        logger.info(f'🔍 Content-Type: {response.headers.get("Content-Type", "Unknown")}')
        logger.info('🔍' + '='*50)

        _record_call(response, duration)
        return response

    def _record_call(response, duration):
        """Add this request to its service's call history (admin UI).

        Never raises: a bookkeeping failure must not turn a good response
        into a 500.
        """
        try:
            route = match_route(request.path, app.config.get('BACKEND_ROUTES', {}))
            if not route:
                return  # /admin, /health, unknown paths - not a service call

            status = response.status_code
            error = g.get('proxy_error')
            # The proxy's own refusals (401, 404, 429, 502) say why in a small
            # JSON body. Read it only when it is cheap and safe: never a
            # streamed body, never anything large.
            if (not error and status >= 400 and not response.is_streamed
                    and response.is_json and (response.content_length or 0) < 4096):
                body = response.get_json(silent=True)
                if isinstance(body, dict):
                    error = body.get('error') or body.get('message')

            request_log.record(route, {
                'at': round(time.time(), 3),
                'method': request.method,
                'path': redact_path(request.path, app.config.get('PUBLIC_ROUTES', ())),
                'status': status,
                'ms': int(duration * 1000),
                'client': client_of(request),
                'backend': g.get('proxy_backend'),
                'error': str(error)[:300] if error else None,
                'kind': 'ws' if request.headers.get('Upgrade', '').lower() == 'websocket' else 'http',
            })
        except Exception as e:  # pragma: no cover - defensive
            logger.warning(f'call history: could not record request ({e})')

    # Initialize API key manager
    api_key_manager.initialize_with_app(app)

    # An unset master key is fail-closed, not fail-open: no master key is
    # registered, so every admin write endpoint refuses. Say so at boot rather
    # than letting it surface later as a confusing 403 from the management UI.
    if not app.config.get('MASTER_API_KEY'):
        logger.warning('=' * 60)
        logger.warning('MASTER_API_KEY is not set.')
        logger.warning('Admin write endpoints and the management UI login will')
        logger.warning('be refused until it is. Generate one with:')
        logger.warning('    python -c "import secrets; print(secrets.token_urlsafe(32))"')
        logger.warning('then put it in .env as MASTER_API_KEY=...')
        logger.warning('=' * 60)

    # Register blueprints
    app.register_blueprint(proxy_bp)
    app.register_blueprint(admin_bp, url_prefix='/admin')

    # Load routes and backends from MongoDB, seeding it from .env on first run.
    # Must happen BEFORE HealthService is constructed: it snapshots
    # BACKEND_ROUTES to build its status table, so a later swap would leave it
    # monitoring the .env set instead of the database one.
    from proxy_server.services import config_store
    config_store.apply_to_app(app)

    # Initialize services
    monitoring_service = MonitoringService()
    health_service = HealthService(app.config)

    # Store services in app context
    app.monitoring_service = monitoring_service
    app.health_service = health_service

    app.config.update({
        'MAX_CONTENT_LENGTH': 1024 * 1024 * 1024,  # 1GB limit
        'REQUEST_TIMEOUT': 300,                     # 5 minutes for regular requests
        'LARGE_FILE_TIMEOUT': 1800,                # 30 minutes for large files
        'UPLOAD_FOLDER': 'temp_uploads/',
        'SEND_FILE_MAX_AGE_DEFAULT': 0
    })

    # Link health service with load balancer
    with app.app_context():
        from proxy_server.core.proxy import proxy_core
        health_service.set_load_balancer_ref(proxy_core.load_balancer)

    # Start background services
    health_service.start_monitoring()

    # Register cleanup
    atexit.register(cleanup_services, health_service)

    logger.info("Flask application created with debug middleware and enhanced CORS")
    return app

def cleanup_services(health_service):
    """Cleanup background services"""
    health_service.stop_monitoring()
    logger.info("Background services stopped")
