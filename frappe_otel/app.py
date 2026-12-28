from frappe.app import application
from opentelemetry.instrumentation.wsgi import OpenTelemetryMiddleware

from frappe_otel.stuck_requests import StuckRequestLog

application = StuckRequestLog(OpenTelemetryMiddleware(application))
