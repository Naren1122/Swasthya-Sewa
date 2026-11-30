import logging
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)


class RateLimitMiddleware:
    """
    Lightweight Redis-backed sliding-window rate limiter for high-risk POST routes
    (slot holds, login/signup, and payment initiation) to prevent spam and abuse.
    Fails open if cache is temporarily unreachable so legitimate users are never blocked.
    """

    RATE_LIMITS = {
        '/appointments/hold/': (20, 60),
        '/accounts/login/': (15, 60),
        '/accounts/signup/': (10, 60),
        '/payments/initiate/': (15, 60),
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == 'POST':
            rule = self._match_rule(request.path)
            if rule and self._is_rate_limited(request, *rule):
                return self._rate_limit_response(request)
        return self.get_response(request)

    def _match_rule(self, path):
        for prefix, limits in self.RATE_LIMITS.items():
            if path.startswith(prefix):
                return limits
        return None

    def _get_client_key(self, request):
        if getattr(request, 'user', None) and request.user.is_authenticated:
            identity = f"user:{request.user.id}"
        else:
            forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
            ip = forwarded.split(',')[0].strip() if forwarded else request.META.get('REMOTE_ADDR', 'unknown')
            identity = f"ip:{ip}"
        return f"ratelimit:{request.path}:{identity}"

    def _is_rate_limited(self, request, max_requests, window_seconds):
        key = self._get_client_key(request)
        try:
            added = cache.add(key, 1, timeout=window_seconds)
            if added:
                return False
            count = cache.incr(key)
            return count > max_requests
        except Exception as err:
            logger.warning("RateLimitMiddleware cache unavailable: %s", err)
            return False

    def _rate_limit_response(self, request):
        msg = "Too many requests. Please wait a moment before trying again."
        if request.headers.get('HX-Request'):
            try:
                html = render_to_string('components/toast_error_oob.html', {'error_message': msg})
                return HttpResponse(html, status=429)
            except Exception:
                return HttpResponse(
                    f'<div id="toast-container" hx-swap-oob="beforeend">'
                    f'<div class="alert alert-warning text-xs py-2 px-4 shadow rounded-xl">{msg}</div>'
                    f'</div>',
                    status=429,
                )
        if request.path.startswith('/api/'):
            return JsonResponse({'success': False, 'error': {'code': 'RATE_LIMITED', 'message': msg}}, status=429)
        return HttpResponse(msg, status=429)

class GlobalExceptionMiddleware:
    """
    Smart Global Exception Middleware for Dual-Engine Architecture (HTMX + DRF).
    
    Catches all uncaught server exceptions across the application and formats
    the response dynamically based on the client type:
    
    1. HTMX Client (`HX-Request: true`):
       Returns an Out-of-Band (OOB) DaisyUI toast alert with HTTP 500.
       HTMX automatically injects the toast into `#toast-container` without
       breaking the layout or replacing small partial targets with a full 500 page.
       
    2. DRF REST API Client (`/api/`):
       Returns a uniform, standardized JSON error envelope with HTTP 500.
       
    3. Standard Web Browser:
       Returns `None` to allow Django's root `handler500` to render the styled 500 page.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        # Log the full exception traceback for debugging and audit
        logger.error(
            f"Unhandled Exception at {request.method} {request.path}: {str(exception)}",
            exc_info=True,
            extra={'user': getattr(request, 'user', None)}
        )

        # 1. Handle HTMX Requests
        if request.headers.get('HX-Request'):
            try:
                html = render_to_string('components/toast_error_oob.html', {
                    'error_message': 'An unexpected error occurred while processing your request. Please try again.'
                })
                return HttpResponse(html, status=500)
            except Exception as render_err:
                logger.critical(f"Failed to render HTMX error toast: {render_err}")
                return HttpResponse(
                    '<div id="toast-container" hx-swap-oob="beforeend">'
                    '<div class="alert alert-error text-white text-xs py-2 px-4 shadow rounded-xl">An unexpected error occurred.</div>'
                    '</div>',
                    status=500
                )

        # 2. Handle REST API Requests
        if request.path.startswith('/api/'):
            return JsonResponse({
                'success': False,
                'error': {
                    'code': 'INTERNAL_SERVER_ERROR',
                    'message': 'An unexpected server error occurred. Please try again later.'
                }
            }, status=500)

        # 3. Standard Browser: Pass to Django's root handler500
        return None
