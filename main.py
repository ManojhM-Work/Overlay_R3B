import os
import time
import threading
import uuid
import json
import asyncio
import random
from datetime import datetime
from typing import Optional, Any, Tuple
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request, Depends
from fastapi.responses import JSONResponse, FileResponse
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.staticfiles import StaticFiles

from models import VerifyReserveRequest, VerifyReserveResponse, MerchantVerifyReserveRequest, SCTInitiationRequest, SCTInitiationResponse, VerifyDebtorAccountRequest, VerifyDebtorAccountResponse, SCTInitiationRequestV2
from logger_helper import logger
import config
import response_codes_catalog

# Thread-safe queue to feed dynamic traffic events directly to the Tkinter GUI thread
_traffic_queue = None

# Thread-safe global transaction counters
stats_lock = threading.Lock()
stats = {
    "total": 0,
    "processed": 0,
    "errors": 0
}

# Thread-safe global in-memory poll counter
poll_counter_lock = threading.Lock()
poll_counter = {}

# Thread-safe global transaction storage (for tracking transaction types/metadata)
transaction_store_lock = threading.Lock()
transaction_store = {}

# Capped list for in-memory history storage
history_lock = threading.Lock()
history_records = []
MAX_HISTORY_LEN = 1000

def set_traffic_queue(q):
    global _traffic_queue
    _traffic_queue = q

def reset_stats():
    global stats, poll_counter, history_records, transaction_store
    with stats_lock:
        stats = {
            "total": 0,
            "processed": 0,
            "errors": 0
        }
    with poll_counter_lock:
        poll_counter.clear()
    with transaction_store_lock:
        transaction_store.clear()
    with history_lock:
        history_records.clear()

def add_history_record(record):
    with history_lock:
        if len(history_records) >= MAX_HISTORY_LEN:
            history_records.pop(0)
        history_records.append(record)

# FastAPI App
app_description = """



High-performance REST API Stub and Performance Testing Simulator.

"""

app = FastAPI(
    title="Expleo BE Simulator",
    description=app_description,
    version="v0.2",
    # contact={
    #     "name": "Expleo PT Team",
    #     "email": "manojh.muthusamy@expleogroup.com",
    # },
    docs_url=None,
    redoc_url=None
)

static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

# @app.get("/about", tags=["System Information"], include_in_schema=True)
# async def get_about_info():
#     """
#     Returns enterprise system metadata, version details, and support contacts.
#     """
#     return {
#         "app_name": "Expleo BE Simulator",
#         "version": "v0.2",
#         "developed_and_maintained_by": "Expleo PT Team",
#         "query_contacts": [
#             {"name": "Jayanthan Subramanian", "email": "jayanthan.subramanian@expleogroup.com"},
#             {"name": "Manojh Muthusamy", "email": "manojh.muthusamy@expleogroup.com"},
#             {"name": "Srivatsan Kannan", "email": "srivatsan.kannan@expleogroup.com"}
#         ],
#         "copyright": "© Expleo Group | Enterprise Solutions"
#     }

@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html():
    if os.path.exists(os.path.join(static_dir, "swagger-ui-bundle.js")):
        js_url = "/static/swagger-ui-bundle.js"
        css_url = "/static/swagger-ui.css"
    else:
        js_url = "https://cdnjs.cloudflare.com/ajax/libs/swagger-ui/5.9.0/swagger-ui-bundle.min.js"
        css_url = "https://cdnjs.cloudflare.com/ajax/libs/swagger-ui/5.9.0/swagger-ui.min.css"

    favicon_url = "/static/app_icon.png" if os.path.exists(os.path.join(static_dir, "app_icon.png")) else "/favicon.ico"

    return get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=app.title + " - Swagger UI",
        oauth2_redirect_url=app.swagger_ui_oauth2_redirect_url,
        swagger_js_url=js_url,
        swagger_css_url=css_url,
        swagger_favicon_url=favicon_url,
    )

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Template", "app_icon.png")
    if os.path.exists(icon_path):
        return FileResponse(icon_path, media_type="image/png")
    return JSONResponse({"detail": "Not found"}, status_code=404)

@app.middleware("http")
async def endpoint_context_middleware(request: Request, call_next):
    path = request.url.path
    endpoint_key = "buyer"
    if "/p2b/payments/verify-reserve-buyer-iban" in path:
        endpoint_key = "buyer"
    elif "/payments/reserve" in path:
        endpoint_key = "buyer"
    elif "/p2b/payments/verify-reserve-merchant-iban" in path:
        endpoint_key = "merchant"
    elif "/p2b/payments/sct-initiation" in path:
        endpoint_key = "sct_legacy"
    elif "/payments/verify-debtor-account" in path:
        endpoint_key = "verify_debtor"
    elif "/payments/sct-initiation" in path:
        endpoint_key = "sct_x2x"

    from config import active_endpoint
    token = active_endpoint.set(endpoint_key)
    try:
        response = await call_next(request)
        return response
    finally:
        active_endpoint.reset(token)

_logging_task = None

async def periodic_logger():
    last_total = 0
    idle_logged = False

    while True:
        await asyncio.sleep(5)
        logging_enabled = config.Config.get("server", "logging_enabled", default=True)
        if logging_enabled:
            with stats_lock:
                current_total = stats['total']
                current_processed = stats['processed']
                current_errors = stats['errors']

            if current_total == 0:
                last_total = 0
                idle_logged = False
                continue

            log_msg = f"[{datetime.now().isoformat()}] Processed: {current_processed} | Total: {current_total} | Errors: {current_errors}"

            if current_total > last_total:
                logger.info(log_msg)
                last_total = current_total
                idle_logged = False
            elif current_total == last_total and not idle_logged:
                logger.info(f"{log_msg} (Test Stopped/Idle)")
                idle_logged = True

@app.on_event("startup")
async def startup_event():
    global _logging_task
    _logging_task = asyncio.create_task(periodic_logger())

@app.on_event("shutdown")
async def shutdown_event():
    if _logging_task:
        _logging_task.cancel()

@app.get("/health")
def health_check():
    return {"status": "UP", "timestamp": datetime.now().isoformat()}

# Standard UAEIPP Error Outcomes mapping
ERROR_OUTCOMES = {
    400: ("400", "Bad Request"),
    401: ("401", "Unauthorized"),
    403: ("403", "Forbidden"),
    404: ("404", "Not Found"),
    409: ("409", "Conflict"),
    422: ("422", "Unprocessable Entity"),
    429: ("429", "Too Many Requests"),
    500: ("500", "Internal Server Error"),
    502: ("502", "Bad Gateway"),
    503: ("503", "Service Unavailable"),
    504: ("504", "Gateway Timeout")
}

def normalize_post_mode(mode: str) -> str:
    if mode == "201": return "201 - 000"
    if mode == "202": return "202 - 000"
    return response_codes_catalog.normalize_code(mode, default_fallback="201 - 000")

def normalize_get_mode(mode: str) -> str:
    if mode == "200": return "200 - 000"
    if mode == "202": return "202 - 000"
    return response_codes_catalog.normalize_code(mode, default_fallback="200 - 000")

def normalize_delete_mode(mode: str) -> str:
    if mode == "200": return "200 - 022"
    if mode == "202": return "202 - 023"
    return response_codes_catalog.normalize_code(mode, default_fallback="200 - 022")

def parse_response_mode(response_mode: str, fallback_outcome: str = "000") -> Tuple[int, str, str]:
    if not response_mode:
        return 200, fallback_outcome, ""

    mode_str = str(response_mode).strip()
    while mode_str.endswith("-") or mode_str.endswith(" "):
        mode_str = mode_str[:-1].strip()

    parts = [p.strip() for p in mode_str.split(" - ") if p.strip()]
    if not parts:
        return 200, fallback_outcome, ""
    try:
        status_code = int(parts[0])
    except ValueError:
        status_code = 200

    if len(parts) > 1:
        outcome = parts[1].rstrip(" -").strip()
        error_msg = parts[2].strip() if len(parts) > 2 else ""
    else:
        if status_code in (200, 201, 202):
            outcome = fallback_outcome
            error_msg = ""
        else:
            err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Simulated Error"))
            outcome = err_info[0]
            error_msg = err_info[1]

    if not error_msg and status_code not in (200, 201, 202):
        err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Simulated Error"))
        error_msg = err_info[1]

    return status_code, outcome, error_msg

def check_last_6_digits(val: Optional[str]) -> Optional[str]:
    """
    Checks if val is present and its last 6 characters are numeric.
    If so, extracts 1st 3 digits as HTTP status code and 2nd 3 digits as outcome tag.
    Checks if BOTH HTTP code and outcome code pair (f"{http_code} - {outcome}") exist in response_codes_catalog.
    If matched, returns the catalog response mode string.
    If not matched in catalog, returns None (falls back to default UI response code).
    """
    if val and isinstance(val, str):
        cleaned = val.strip()
        if len(cleaned) >= 6 and cleaned[-6:].isdigit():
            code_str = cleaned[-6:]
            http_code_str = code_str[:3]
            outcome_str = code_str[3:]
            target_key = f"{http_code_str} - {outcome_str}"
            if target_key in response_codes_catalog.CODE_LOOKUP_MAP:
                return response_codes_catalog.CODE_LOOKUP_MAP[target_key]
    return None


import config
import response_codes_catalog
import jws_helper

def make_response_headers(request_headers: dict, response_payload: Optional[Any] = None) -> dict:
    def get_str(key, fallback="N/A"):
        val = request_headers.get(key)
        if val is None:
            # Case insensitive fallback search if key not found directly
            for k, v in request_headers.items():
                if k.lower() == key.lower() and v is not None:
                    return str(v)
            return fallback
        return str(val)

    jws_sig = ""
    if response_payload is not None:
        try:
            key_path = config.Config.get("server", "ssl_keyfile", default="certs/server.key")
            cert_path = config.Config.get("server", "ssl_certfile", default="certs/server.crt")
            if not key_path or not os.path.exists(key_path):
                key_path = "certs/server.key"
            if not cert_path or not os.path.exists(cert_path):
                cert_path = "certs/server.crt"

            if os.path.exists(key_path):
                jws_sig = jws_helper.compose_detached_jws(
                    payload=response_payload,
                    private_key_input=key_path,
                    cert_input=cert_path if os.path.exists(cert_path) else None
                )
        except Exception as e:
            logger.warning(f"Could not generate JWS signature: {e}")

    if not jws_sig:
        req_sig = get_str("x-jws-signature", "")
        if req_sig and req_sig.startswith("eyJ"):
            jws_sig = req_sig
        else:
            try:
                key_path = "certs/server.key"
                cert_path = "certs/server.crt"
                if os.path.exists(key_path):
                    jws_sig = jws_helper.compose_detached_jws(
                        payload={},
                        private_key_input=key_path,
                        cert_input=cert_path if os.path.exists(cert_path) else None
                    )
            except Exception:
                jws_sig = req_sig if (req_sig and req_sig not in ("detached-signature", "Detached signature")) else "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpPU0UiLCJraWQiOiJkZWZhdWx0In0..signature"

    return {
        "x-idempotency-key": get_str("x-idempotency-key"),
        "X-Request-ID": get_str("x-request-id"),
        "x-timestamp": datetime.now().isoformat(),
        "x-ratelimit-remaining": "8",
        "x-ratelimit-limit": "10",
        "x-ratelimit-reset": str(int(time.time()) + 60),
        "x-jws-signature": jws_sig,
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-XSS-Protection": "1; mode=block",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'"
    }

def send_traffic_update(
    endpoint_name: str, 
    method: str,
    req_json: Optional[dict], 
    resp_json: Optional[dict], 
    status: str,
    elapsed_ms: float,
    corr_id: str,
    msg_id: str,
    poll_count: int,
    headers: dict,
    resp_headers: dict
):
    global stats
    with stats_lock:
        current_total = stats["total"]
        current_processed = stats["processed"]
        current_errors = stats["errors"]

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Add to in-memory history
    record = {
        "timestamp": timestamp,
        "endpoint": endpoint_name,
        "method": method,
        "request": req_json,
        "response": resp_json,
        "status": status,
        "poll_number": poll_count,
        "elapsed_time": elapsed_ms
    }
    add_history_record(record)

    if _traffic_queue is not None:
        try:
            high_perf = config.Config.get("server", "high_perf", default=False)
            
            if high_perf:
                _traffic_queue.put_nowait({
                    "stats": {
                        "total": current_total,
                        "processed": current_processed,
                        "errors": current_errors
                    }
                })
            else:
                # Format a user-friendly inspector view
                req_view = (
                    f"--- REQUEST METADATA ---\n"
                    f"Timestamp: {timestamp}\n"
                    f"Endpoint:  {endpoint_name}\n"
                    f"Method:    {method}\n"
                    f"Headers:\n{json.dumps(headers, indent=2)}\n\n"
                    f"--- REQUEST PAYLOAD ---\n"
                    f"{json.dumps(req_json, indent=2) if req_json else 'N/A'}"
                )
                
                resp_view = (
                    f"--- RESPONSE METADATA ---\n"
                    f"Returned Status Code: {status}\n"
                    f"Elapsed Time:        {elapsed_ms:.2f} ms\n"
                    f"Poll Count:          {poll_count}\n"
                    f"Headers:\n{json.dumps(resp_headers, indent=2)}\n\n"
                    f"--- RESPONSE PAYLOAD ---\n"
                    f"{json.dumps(resp_json, indent=2) if resp_json else 'N/A'}"
                )

                _traffic_queue.put_nowait({
                    "input_queue": f"{method} {endpoint_name}",
                    "output_queue": f"HTTP {status}",
                    "request_xml": req_view,
                    "response_xml": resp_view,
                    "biz_msg_idr": corr_id,
                    "msg_id": msg_id,
                    "timestamp": timestamp,
                    "status": f"HTTP {status}",
                    "stats": {
                        "total": current_total,
                        "processed": current_processed,
                        "errors": current_errors
                    }
                })
        except Exception as e:
            logger.error(f"Failed to push to traffic queue: {e}")

# Override validation handler to return strict UAEIPP-style validation messages
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    global stats
    with stats_lock:
        stats["total"] += 1
        stats["errors"] += 1
        current_total = stats["total"]

    start_time = time.perf_counter()
    errors = exc.errors()
    error_msg = "; ".join([f"{'.'.join(str(loc) for loc in err['loc'])}: {err['msg']}" for err in errors])
    
    transaction_type = "N/A"
    merchant_trx_id = "N/A"
    transaction_id = "N/A"
    
    try:
        body = await request.json()
        if isinstance(body, dict):
            transaction_type = body.get("transactionType", "N/A")
            merchant_trx_id = body.get("merchantTrxId", "N/A")
            transaction_id = body.get("transactionId", "N/A")
    except Exception:
        pass

    raw_headers = dict(request.headers)
    resp_body = {
        "outcome": "999",
        "errorMsg": f"Schema Validation Error - {error_msg}",
        "transactionType": transaction_type,
        "merchantTrxId": merchant_trx_id
    }
    
    resp_headers = make_response_headers(raw_headers, response_payload=resp_body)
    elapsed_ms = (time.perf_counter() - start_time) * 1000
    
    # Report to logs and UI
    logger.error(f"[TRANS #{current_total}] Request schema validation failed: {error_msg}")
    send_traffic_update(
        endpoint_name=request.url.path,
        method=request.method,
        req_json={"validation_errors": errors},
        resp_json=resp_body,
        status="422",
        elapsed_ms=elapsed_ms,
        corr_id=raw_headers.get("x-idempotency-key", "N/A"),
        msg_id=transaction_id,
        poll_count=0,
        headers=raw_headers,
        resp_headers=resp_headers
    )
    
    return JSONResponse(status_code=422, content=resp_body, headers=resp_headers)


def select_random_response(endpoint: str) -> str:
    if endpoint == "POST":
        options = response_codes_catalog.POST_RESPONSE_OPTIONS
    elif endpoint == "GET":
        options = response_codes_catalog.GET_RESPONSE_OPTIONS
    else:  # DELETE
        options = response_codes_catalog.DELETE_RESPONSE_OPTIONS
    return random.choice(options)


async def handle_timeout_and_no_response(request: Request, delay_sec: float, timeout_mode: str, details_label: str):
    logger.info(f"Simulating {details_label} using mode: {timeout_mode}")
    if timeout_mode == "Sleep":
        # Mode 1: Sleep longer than configured delay (simulate sleep timeout)
        sleep_time = max(delay_sec + 5.0, 10.0)
        await asyncio.sleep(sleep_time)
        return JSONResponse(
            status_code=504, 
            content={"outcome": "999", "errorMsg": "Gateway Timeout Simulated", "transactionType": "N/A", "merchantTrxId": "N/A"}
        )
    elif timeout_mode == "Never Respond":
        # Mode 2: Never respond (infinite sleep)
        await asyncio.sleep(3600.0)
        return JSONResponse(
            status_code=504, 
            content={"outcome": "999", "errorMsg": "Infinite Timeout Simulated", "transactionType": "N/A", "merchantTrxId": "N/A"}
        )
    elif timeout_mode == "Close Connection":
        # Mode 3: Close connection immediately
        transport = request.scope.get("transport")
        if transport:
            transport.close()
        raise asyncio.CancelledError()


# Header Validation Dependency
async def validate_headers(
    request: Request,
    x_idempotency_key: str = Header(..., alias="x-idempotency-key"),
    x_request_id: str = Header(..., alias="x-request-id"),
    x_timestamp: str = Header(..., alias="x-timestamp"),
    client_id: str = Header(..., alias="client-id"),
    authorization: str = Header(..., alias="authorization"),
    x_jws_signature: Optional[str] = Header(None, alias="x-jws-signature"),
    buyerBankUserId: Optional[str] = Header(None, alias="buyerBankUserId")
):
    return {
        "x-idempotency-key": x_idempotency_key,
        "x-request-id": x_request_id,
        "x-timestamp": x_timestamp,
        "client-id": client_id,
        "authorization": authorization,
        "x-jws-signature": x_jws_signature,
        "buyerBankUserId": buyerBankUserId
    }


async def validate_merchant_headers(
    request: Request,
    x_idempotency_key: str = Header(..., alias="x-idempotency-key"),
    x_request_id: str = Header(..., alias="x-request-id"),
    x_timestamp: str = Header(..., alias="x-timestamp"),
    client_id: str = Header(..., alias="client-id"),
    authorization: str = Header(..., alias="authorization"),
    x_jws_signature: str = Header(..., alias="x-jws-signature"),
    merchantBankUserId: str = Header(..., alias="merchantBankUserId"),
    x_channel_name: str = Header(..., alias="x-channel-name")
):
    return {
        "x-idempotency-key": x_idempotency_key,
        "x-request-id": x_request_id,
        "x-timestamp": x_timestamp,
        "client-id": client_id,
        "authorization": authorization,
        "x-jws-signature": x_jws_signature,
        "merchantBankUserId": merchantBankUserId,
        "x-channel-name": x_channel_name
    }


async def validate_sct_headers(
    request: Request,
    x_idempotency_key: str = Header(..., alias="x-idempotency-key"),
    x_request_id: str = Header(..., alias="x-request-id"),
    x_timestamp: str = Header(..., alias="x-timestamp"),
    client_id: str = Header(..., alias="client-id"),
    authorization: str = Header(..., alias="authorization"),
    x_jws_signature: str = Header(..., alias="x-jws-signature"),
    BankUserId: str = Header(..., alias="BankUserId"),
    authorizationType: str = Header(..., alias="authorizationType"),
    x_channel_name: str = Header(..., alias="x-channel-name")
):
    return {
        "x-idempotency-key": x_idempotency_key,
        "x-request-id": x_request_id,
        "x-timestamp": x_timestamp,
        "client-id": client_id,
        "authorization": authorization,
        "x-jws-signature": x_jws_signature,
        "BankUserId": BankUserId,
        "authorizationType": authorizationType,
        "x-channel-name": x_channel_name
    }


async def validate_debtor_account_headers(
    request: Request,
    x_idempotency_key: str = Header(..., alias="x-idempotency-key"),
    x_request_id: str = Header(..., alias="x-request-id"),
    x_timestamp: str = Header(..., alias="x-timestamp"),
    client_id: str = Header(..., alias="client-id"),
    authorization: str = Header(..., alias="authorization"),
    x_jws_signature: str = Header(..., alias="x-jws-signature"),
    debtorBankUserId: str = Header(..., alias="debtorBankUserId"),
    x_channel_name: str = Header(..., alias="x-channel-name")
):
    return {
        "x-idempotency-key": x_idempotency_key,
        "x-request-id": x_request_id,
        "x-timestamp": x_timestamp,
        "client-id": client_id,
        "authorization": authorization,
        "x-jws-signature": x_jws_signature,
        "debtorBankUserId": debtorBankUserId,
        "x-channel-name": x_channel_name
    }





# ---------------------------------------------------------
# 1. POST Verify Reserve Buyer IBAN
# ---------------------------------------------------------
@app.post("/p2b/payments/verify-reserve-buyer-iban")
async def verify_reserve_buyer_iban(
    request: Request,
    payload: VerifyReserveRequest,
    headers: dict = Depends(validate_headers)
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    req_json = payload.dict(by_alias=True)
    transaction_id = payload.transactionId
    merchant_trx_id = payload.merchantTrxId if payload.merchantTrxId else "N/A"
    trx_type = payload.transactionType if payload.transactionType else "P613"

    # Read configuration values
    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")
    logging_enabled = config.Config.get("server", "logging_enabled", default=True)

    # Determine POST Response Mode
    override_mode = (
        check_last_6_digits(getattr(payload, 'reason', None)) or
        check_last_6_digits(payload.payment.reason if getattr(payload, 'payment', None) else None) or
        check_last_6_digits(payload.merchant.merchantName if getattr(payload, 'merchant', None) else None) or
        check_last_6_digits(payload.buyer.name if getattr(payload, 'buyer', None) else None) or
        check_last_6_digits(
            payload.creditorAccount.creditorName if getattr(payload, 'creditorAccount', None) else (
                payload.creditor.creditorAccount.creditorName if getattr(payload, 'creditor', None) and getattr(payload.creditor, 'creditorAccount', None) else None
            )
        ) or
        check_last_6_digits(
            payload.debtorAccount.debtorName if getattr(payload, 'debtorAccount', None) else (
                payload.debtor.debtorAccount.debtorName if getattr(payload, 'debtor', None) and getattr(payload.debtor, 'debtorAccount', None) else None
            )
        )
    )
    if override_mode:
        response_mode = override_mode
    elif random_response:
        response_mode = select_random_response("POST")
    else:
        response_mode = config.Config.get("server", "post_response_mode", default="201 - 000")

    response_mode = normalize_post_mode(response_mode)

    # Apply Delay non-blockingly
    if delay > 0:
        await asyncio.sleep(delay)

    # Initialize headers
    resp_headers = make_response_headers(headers)

    # Log variables
    elapsed_ms = (time.perf_counter() - start_time) * 1000
    thread_id = threading.get_ident()

    # Handle Timeouts
    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/p2b/payments/verify-reserve-buyer-iban", "POST", req_json, None, 
            "TIMEOUT", elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    # Handle Standard Status Codes
    status_code, outcome, error_msg = parse_response_mode(response_mode, fallback_outcome="000")

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
        "transactionType": trx_type,
        "merchantTrxId": merchant_trx_id
    }

    if status_code in (201, 202) and outcome == "000":
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    # Always record transaction details for GET polling lookup
    if transaction_id:
        with poll_counter_lock:
            if len(poll_counter) > 5000:
                keys_to_del = list(poll_counter.keys())[:1000]
                for k in keys_to_del:
                    poll_counter.pop(k, None)
            if transaction_id not in poll_counter:
                poll_counter[transaction_id] = 0

        auth_id = f"authId{random.randint(1000000000, 9999999999)}"
        with transaction_store_lock:
            if len(transaction_store) > 5000:
                keys_to_del = list(transaction_store.keys())[:1000]
                for k in keys_to_del:
                    transaction_store.pop(k, None)
            transaction_store[transaction_id] = {
                "transactionType": trx_type,
                "merchantTrxId": merchant_trx_id,
                "authorisationId": auth_id,
                "authorizationID": auth_id
            }

    # Periodic logging handles output

    resp_headers = make_response_headers(headers, response_payload=resp_body)
    send_traffic_update(
        "/p2b/payments/verify-reserve-buyer-iban", "POST", req_json, resp_body, 
        str(status_code), elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 2. GET Poll Verify Reserve Buyer IBAN
# ---------------------------------------------------------
@app.get("/p2b/payments/verify-reserve-buyer-iban")
async def get_verify_reserve_buyer_iban(
    request: Request,
    transactionId: Optional[str] = None,
    merchantTrxId: Optional[str] = None
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    raw_headers = dict(request.headers)

    # Read configuration values
    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")
    poll_success_count = int(config.Config.get("server", "poll_success_count", default=3))
    logging_enabled = config.Config.get("server", "logging_enabled", default=True)

    # Determine GET Response Mode
    if random_response:
        response_mode = select_random_response("GET")
    else:
        response_mode = config.Config.get("server", "get_response_mode", default="200 - 000")

    response_mode = normalize_get_mode(response_mode)

    # Retrieve correlation keys
    corr_id = raw_headers.get("x-idempotency-key", "N/A")
    msg_id = transactionId if transactionId else "N/A"

    # Increment Polling Counter if transaction exists and mode is 200/dynamic polling
    current_poll = 0
    if transactionId:
        with poll_counter_lock:
            if transactionId in poll_counter:
                poll_counter[transactionId] += 1
                current_poll = poll_counter[transactionId]
            else:
                poll_counter[transactionId] = 1
                current_poll = 1

    # Apply Delay non-blockingly
    if delay > 0:
        await asyncio.sleep(delay)

    # Initialize headers
    resp_headers = make_response_headers(raw_headers)

    # Log variables
    elapsed_ms = (time.perf_counter() - start_time) * 1000
    thread_id = threading.get_ident()

    # Handle Timeouts
    is_immediate_timeout = response_mode in ("Timeout", "No Response")
    is_polling_timeout = (response_mode == "Timeout - Polling" and current_poll >= poll_success_count)
    
    if is_immediate_timeout or is_polling_timeout:
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/p2b/payments/verify-reserve-buyer-iban", "GET", {"transactionId": transactionId, "merchantTrxId": merchantTrxId}, None, 
            "TIMEOUT", elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
        )
        effective_response_mode = "Timeout" if response_mode == "Timeout - Polling" else response_mode
        return await handle_timeout_and_no_response(request, delay, timeout_mode, effective_response_mode)

    # Evaluate dynamic success counter for polling-eligible responses
    polling_eligible_modes = ("200 - 000", "202 - 000", "Timeout - Polling")
    if current_poll < poll_success_count and response_mode in polling_eligible_modes:
        # Still processing, return 202 Accepted
        status_code = 202
        outcome = "000"
        error_msg = ""
    else:
        # Poll limit reached, return the configured final response (Success or Failure)
        parts = response_mode.split(" - ")
        status_code = int(parts[0])
        if len(parts) > 1:
            outcome = parts[1]
            error_msg = parts[2] if len(parts) > 2 else ""
        else:
            # Backward compatibility fallback
            if status_code in (200, 202):
                outcome = "000"
                error_msg = ""
            else:
                err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Polling Error"))
                outcome = err_info[0]
                error_msg = err_info[1]

    # Look up transaction metadata
    trx_type = "P613"
    resolved_merchant_trx_id = merchantTrxId if merchantTrxId else "N/A"
    with transaction_store_lock:
        if transactionId and transactionId in transaction_store:
            trx_type = transaction_store[transactionId].get("transactionType", "P613")
            if not merchantTrxId:
                resolved_merchant_trx_id = transaction_store[transactionId].get("merchantTrxId", "N/A")
        elif transaction_store:
            latest_tx = list(transaction_store.values())[-1]
            trx_type = latest_tx.get("transactionType", "P613")
            if not merchantTrxId:
                resolved_merchant_trx_id = latest_tx.get("merchantTrxId", "N/A")

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
        "transactionType": trx_type,
        "merchantTrxId": resolved_merchant_trx_id
    }

    if status_code in (200, 202) and outcome == "000":
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    # Periodic logging handles output

    resp_headers = make_response_headers(raw_headers, response_payload=resp_body)
    send_traffic_update(
        "/p2b/payments/verify-reserve-buyer-iban", "GET", {"transactionId": transactionId, "merchantTrxId": merchantTrxId}, resp_body, 
        str(status_code), elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 1b. POST Verify Reserve Merchant IBAN
# ---------------------------------------------------------
@app.post("/p2b/payments/verify-reserve-merchant-iban")
async def verify_reserve_merchant_iban(
    request: Request,
    payload: MerchantVerifyReserveRequest,
    headers: dict = Depends(validate_merchant_headers)
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    req_json = payload.dict(by_alias=True)
    transaction_id = payload.transactionId
    merchant_trx_id = payload.merchantTrxId if payload.merchantTrxId else "N/A"
    trx_type = payload.transactionType if payload.transactionType else "P7IN"

    # Read configuration values
    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")

    # Determine POST Response Mode
    override_mode = (
        check_last_6_digits(getattr(payload, 'reason', None)) or
        check_last_6_digits(payload.payment.reason if getattr(payload, 'payment', None) else None) or
        check_last_6_digits(payload.merchant.merchantName if getattr(payload, 'merchant', None) else None) or
        check_last_6_digits(payload.buyer.name if getattr(payload, 'buyer', None) else None) or
        check_last_6_digits(
            payload.creditorAccount.creditorName if getattr(payload, 'creditorAccount', None) else (
                payload.creditor.creditorAccount.creditorName if getattr(payload, 'creditor', None) and getattr(payload.creditor, 'creditorAccount', None) else None
            )
        ) or
        check_last_6_digits(
            payload.debtorAccount.debtorName if getattr(payload, 'debtorAccount', None) else (
                payload.debtor.debtorAccount.debtorName if getattr(payload, 'debtor', None) and getattr(payload.debtor, 'debtorAccount', None) else None
            )
        )
    )
    if override_mode:
        response_mode = override_mode
    elif random_response:
        response_mode = select_random_response("POST")
    else:
        response_mode = config.Config.get("server", "post_response_mode", default="201 - 000")

    response_mode = normalize_post_mode(response_mode)

    # Apply Delay non-blockingly
    if delay > 0:
        await asyncio.sleep(delay)

    # Initialize headers
    resp_headers = make_response_headers(headers)

    # Log variables
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    # Handle Timeouts
    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/p2b/payments/verify-reserve-merchant-iban", "POST", req_json, None, 
            "TIMEOUT", elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    # Handle Standard Status Codes
    status_code, outcome, error_msg = parse_response_mode(response_mode, fallback_outcome="000")

    # Generate a random authorization ID if successful
    auth_id = f"authId{random.randint(1000000000, 9999999999)}" if (status_code in (201, 202) and outcome == "000") else None

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
        "transactionType": trx_type,
        "merchantTrxId": merchant_trx_id
    }
    # if auth_id:
        # resp_body["authorisationId"] = auth_id
        # resp_body["authorizationID"] = auth_id

    if status_code in (201, 202) and outcome == "000":
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    # Always record transaction details for GET polling lookup
    if transaction_id:
        with poll_counter_lock:
            if len(poll_counter) > 5000:
                keys_to_del = list(poll_counter.keys())[:1000]
                for k in keys_to_del:
                    poll_counter.pop(k, None)
            if transaction_id not in poll_counter:
                poll_counter[transaction_id] = 0

        if not auth_id:
            auth_id = f"authId{random.randint(1000000000, 9999999999)}"
        with transaction_store_lock:
            if len(transaction_store) > 5000:
                keys_to_del = list(transaction_store.keys())[:1000]
                for k in keys_to_del:
                    transaction_store.pop(k, None)
            transaction_store[transaction_id] = {
                "transactionType": trx_type,
                "merchantTrxId": merchant_trx_id,
                "authorisationId": auth_id,
                "authorizationID": auth_id
            }

    resp_headers = make_response_headers(headers, response_payload=resp_body)
    send_traffic_update(
        "/p2b/payments/verify-reserve-merchant-iban", "POST", req_json, resp_body, 
        str(status_code), elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 2b. GET Poll Verify Reserve Merchant IBAN
# ---------------------------------------------------------
@app.get("/p2b/payments/verify-reserve-merchant-iban")
async def get_verify_reserve_merchant_iban(
    request: Request,
    transactionId: Optional[str] = None,
    merchantTrxId: Optional[str] = None
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    raw_headers = dict(request.headers)

    # Read configuration values
    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")
    poll_success_count = int(config.Config.get("server", "poll_success_count", default=3))

    # Determine GET Response Mode
    if random_response:
        response_mode = select_random_response("GET")
    else:
        response_mode = config.Config.get("server", "get_response_mode", default="200 - 000")

    response_mode = normalize_get_mode(response_mode)

    # Retrieve correlation keys
    corr_id = raw_headers.get("x-idempotency-key", "N/A")
    msg_id = transactionId if transactionId else "N/A"

    # Increment Polling Counter if transaction exists and mode is 200/dynamic polling
    current_poll = 0
    if transactionId:
        with poll_counter_lock:
            if transactionId in poll_counter:
                poll_counter[transactionId] += 1
                current_poll = poll_counter[transactionId]
            else:
                poll_counter[transactionId] = 1
                current_poll = 1

    # Apply Delay non-blockingly
    if delay > 0:
        await asyncio.sleep(delay)

    # Initialize headers
    resp_headers = make_response_headers(raw_headers)

    # Log variables
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    # Handle Timeouts
    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/p2b/payments/verify-reserve-merchant-iban", "GET", {"transactionId": transactionId, "merchantTrxId": merchantTrxId}, None, 
            "TIMEOUT", elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    # Evaluate dynamic success counter if selected response mode starts with 200
    if response_mode.startswith("200"):
        if current_poll < poll_success_count:
            status_code = 202
            outcome = "000"
            error_msg = ""
        else:
            status_code = 200
            outcome = "000"
            error_msg = ""
    else:
        parts = response_mode.split(" - ")
        status_code = int(parts[0])
        if len(parts) > 1:
            outcome = parts[1]
            error_msg = parts[2] if len(parts) > 2 else ""
        else:
            if status_code in (200, 202):
                outcome = "000"
                error_msg = ""
            else:
                err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Polling Error"))
                outcome = err_info[0]
                error_msg = err_info[1]

    # Look up transaction metadata
    trx_type = "P7IN"
    resolved_merchant_trx_id = merchantTrxId if merchantTrxId else "N/A"
    with transaction_store_lock:
        if transactionId and transactionId in transaction_store:
            trx_type = transaction_store[transactionId].get("transactionType", "P7IN")
            if not merchantTrxId:
                resolved_merchant_trx_id = transaction_store[transactionId].get("merchantTrxId", "N/A")
        elif transaction_store:
            latest_tx = list(transaction_store.values())[-1]
            trx_type = latest_tx.get("transactionType", "P7IN")
            if not merchantTrxId:
                resolved_merchant_trx_id = latest_tx.get("merchantTrxId", "N/A")

    # Generate a random authorization ID if successful
    auth_id = f"authId{random.randint(1000000000, 9999999999)}" if (status_code in (200, 202) and outcome == "000") else None

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
        "transactionType": trx_type,
        "merchantTrxId": resolved_merchant_trx_id
    }
    # if auth_id:
    #     resp_body["authorisationId"] = auth_id
    #     resp_body["authorizationID"] = auth_id

    if status_code in (200, 202) and outcome == "000":
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    resp_headers = make_response_headers(raw_headers, response_payload=resp_body)
    send_traffic_update(
        "/p2b/payments/verify-reserve-merchant-iban", "GET", {"transactionId": transactionId, "merchantTrxId": merchantTrxId}, resp_body, 
        str(status_code), elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 1c. POST SCT Initiation
# ---------------------------------------------------------
@app.post("/p2b/payments/sct-initiation")
async def sct_initiation(
    request: Request,
    payload: SCTInitiationRequest,
    headers: dict = Depends(validate_sct_headers)
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    req_json = payload.dict(by_alias=True)
    transaction_id = payload.transactionId
    merchant_trx_id = payload.merchantTrxId if payload.merchantTrxId else "N/A"
    trx_type = payload.transactionType if payload.transactionType else "P6IN"

    # Read configuration values
    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")

    # Determine POST Response Mode
    override_mode = (
        check_last_6_digits(getattr(payload, 'reason', None)) or
        check_last_6_digits(payload.payment.reason if getattr(payload, 'payment', None) else None) or
        check_last_6_digits(payload.merchant.merchantName if getattr(payload, 'merchant', None) else None) or
        check_last_6_digits(payload.buyer.name if getattr(payload, 'buyer', None) else None) or
        check_last_6_digits(
            payload.creditorAccount.creditorName if getattr(payload, 'creditorAccount', None) else (
                payload.creditor.creditorAccount.creditorName if getattr(payload, 'creditor', None) and getattr(payload.creditor, 'creditorAccount', None) else None
            )
        ) or
        check_last_6_digits(
            payload.debtorAccount.debtorName if getattr(payload, 'debtorAccount', None) else (
                payload.debtor.debtorAccount.debtorName if getattr(payload, 'debtor', None) and getattr(payload.debtor, 'debtorAccount', None) else None
            )
        )
    )
    if override_mode:
        response_mode = override_mode
    elif random_response:
        response_mode = select_random_response("POST")
    else:
        response_mode = config.Config.get("server", "post_response_mode", default="201 - 000")

    response_mode = normalize_post_mode(response_mode)

    # Apply Delay non-blockingly
    if delay > 0:
        await asyncio.sleep(delay)

    # Initialize headers
    resp_headers = make_response_headers(headers)

    # Log variables
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    # Handle Timeouts
    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/p2b/payments/sct-initiation", "POST", req_json, None, 
            "TIMEOUT", elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    # Handle Standard Status Codes
    status_code, outcome, error_msg = parse_response_mode(response_mode, fallback_outcome="000")

    # Generate TRN if successful 201/202
    trn = f"trn{random.randint(100000000000, 999999999999)}" if (status_code in (201, 202) and outcome == "000") else None

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
        "transactionType": trx_type,
        "merchantTrxId": merchant_trx_id if merchant_trx_id else "N/A"
    }
    if trn and status_code == 201:
        resp_body["TRN"] = trn

    if status_code in (201, 202) and outcome == "000":
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    # Always record transaction details for GET polling lookup
    if transaction_id:
        with poll_counter_lock:
            if len(poll_counter) > 5000:
                keys_to_del = list(poll_counter.keys())[:1000]
                for k in keys_to_del:
                    poll_counter.pop(k, None)
            if transaction_id not in poll_counter:
                poll_counter[transaction_id] = 0

        with transaction_store_lock:
            if len(transaction_store) > 5000:
                keys_to_del = list(transaction_store.keys())[:1000]
                for k in keys_to_del:
                    transaction_store.pop(k, None)
            transaction_store[transaction_id] = {
                "transactionType": trx_type,
                "merchantTrxId": merchant_trx_id if merchant_trx_id else "N/A",
                "trn": trn or f"trn{random.randint(100000000000, 999999999999)}"
            }

    resp_headers = make_response_headers(headers, response_payload=resp_body)
    send_traffic_update(
        "/p2b/payments/sct-initiation", "POST", req_json, resp_body, 
        str(status_code), elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 2c. GET Poll SCT Initiation
# ---------------------------------------------------------
@app.get("/p2b/payments/sct-initiation")
async def get_sct_initiation(
    request: Request,
    transactionId: Optional[str] = None,
    merchantTrxId: Optional[str] = None
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    raw_headers = dict(request.headers)

    # Read configuration values
    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")
    poll_success_count = int(config.Config.get("server", "poll_success_count", default=3))

    # Determine GET Response Mode
    if random_response:
        response_mode = select_random_response("GET")
    else:
        response_mode = config.Config.get("server", "get_response_mode", default="200 - 000")

    response_mode = normalize_get_mode(response_mode)

    # Retrieve correlation keys
    corr_id = raw_headers.get("x-idempotency-key", "N/A")
    msg_id = transactionId if transactionId else "N/A"

    # Increment Polling Counter if transaction exists and mode is 200/dynamic polling
    current_poll = 0
    if transactionId:
        with poll_counter_lock:
            if transactionId in poll_counter:
                poll_counter[transactionId] += 1
                current_poll = poll_counter[transactionId]
            else:
                poll_counter[transactionId] = 1
                current_poll = 1

    # Apply Delay non-blockingly
    if delay > 0:
        await asyncio.sleep(delay)

    # Initialize headers
    resp_headers = make_response_headers(raw_headers)

    # Log variables
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    # Handle Timeouts
    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/p2b/payments/sct-initiation", "GET", {"transactionId": transactionId, "merchantTrxId": merchantTrxId}, None, 
            "TIMEOUT", elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    # Evaluate dynamic success counter if selected response mode starts with 200
    if response_mode.startswith("200"):
        if current_poll < poll_success_count:
            status_code = 202
            outcome = "000"
            error_msg = ""
        else:
            status_code = 200
            outcome = "000"
            error_msg = ""
    else:
        parts = response_mode.split(" - ")
        status_code = int(parts[0])
        if len(parts) > 1:
            outcome = parts[1]
            error_msg = parts[2] if len(parts) > 2 else ""
        else:
            if status_code in (200, 202):
                outcome = "000"
                error_msg = ""
            else:
                err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Polling Error"))
                outcome = err_info[0]
                error_msg = err_info[1]

    # Look up transaction metadata
    trx_type = "P6IN"
    resolved_merchant_trx_id = merchantTrxId if merchantTrxId else "N/A"
    resolved_trn = None
    with transaction_store_lock:
        if transactionId and transactionId in transaction_store:
            trx_type = transaction_store[transactionId].get("transactionType", "P6IN")
            if not merchantTrxId:
                resolved_merchant_trx_id = transaction_store[transactionId].get("merchantTrxId", "N/A")
            resolved_trn = transaction_store[transactionId].get("trn")
        elif transaction_store:
            latest_tx = list(transaction_store.values())[-1]
            trx_type = latest_tx.get("transactionType", "P6IN")
            if not merchantTrxId:
                resolved_merchant_trx_id = latest_tx.get("merchantTrxId", "N/A")
            resolved_trn = latest_tx.get("trn")

    if not resolved_trn and status_code in (200, 202) and outcome == "000":
        resolved_trn = f"trn{random.randint(100000000000, 999999999999)}"

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
        "transactionType": trx_type,
        "merchantTrxId": resolved_merchant_trx_id
    }
    if resolved_trn and status_code == 200:
        resp_body["TRN"] = resolved_trn

    if status_code in (200, 202) and outcome == "000":
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    resp_headers = make_response_headers(raw_headers, response_payload=resp_body)
    send_traffic_update(
        "/p2b/payments/sct-initiation", "GET", {"transactionId": transactionId, "merchantTrxId": merchantTrxId}, resp_body, 
        str(status_code), elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 1d. POST Verify Debtor Account
# ---------------------------------------------------------
@app.post("/payments/verify-debtor-account")
async def verify_debtor_account(
    request: Request,
    payload: VerifyDebtorAccountRequest,
    headers: dict = Depends(validate_debtor_account_headers)
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    req_json = payload.dict(by_alias=True)
    transaction_id = payload.payment.transactionId
    merchant_trx_id = payload.payment.merchantTrxId
    trx_type = payload.payment.transactionType

    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")

    # Determine POST Response Mode
    override_mode = (
        check_last_6_digits(getattr(payload, 'reason', None)) or
        check_last_6_digits(payload.payment.reason if getattr(payload, 'payment', None) else None) or
        check_last_6_digits(payload.merchant.merchantName if getattr(payload, 'merchant', None) else None) or
        check_last_6_digits(payload.buyer.name if getattr(payload, 'buyer', None) else None) or
        check_last_6_digits(
            payload.creditorAccount.creditorName if getattr(payload, 'creditorAccount', None) else (
                payload.creditor.creditorAccount.creditorName if getattr(payload, 'creditor', None) and getattr(payload.creditor, 'creditorAccount', None) else None
            )
        ) or
        check_last_6_digits(
            payload.debtorAccount.debtorName if getattr(payload, 'debtorAccount', None) else (
                payload.debtor.debtorAccount.debtorName if getattr(payload, 'debtor', None) and getattr(payload.debtor, 'debtorAccount', None) else None
            )
        )
    )
    if override_mode:
        response_mode = override_mode
    elif random_response:
        response_mode = select_random_response("POST")
    else:
        response_mode = config.Config.get("server", "post_response_mode", default="201 - 000")

    response_mode = normalize_post_mode(response_mode)

    if delay > 0:
        await asyncio.sleep(delay)

    resp_headers = make_response_headers(headers)
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/payments/verify-debtor-account", "POST", req_json, None, 
            "TIMEOUT", elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    parts = response_mode.split(" - ")
    status_code = int(parts[0])
    if len(parts) > 1:
        outcome = parts[1]
        error_msg = parts[2] if len(parts) > 2 else ""
    else:
        if status_code in (200, 201, 202):
            outcome = "000"
            error_msg = ""
        else:
            err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Simulated Error"))
            outcome = err_info[0]
            error_msg = err_info[1]

    if status_code == 202:
        outcome = "002"

    auth_id = f"authId{random.randint(1000000000, 9999999999)}" if (status_code in (200, 201, 202) and outcome in ("000", "002")) else None

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
    }
    if auth_id:
        resp_body["authorizationID"] = auth_id
        resp_body["debtorAccount"] = {
            "iban": payload.debtor.debtorAccount.iban,
            "accountIdentifier": payload.debtor.debtorAccount.accountIdentifier
        }

    if status_code in (200, 201, 202) and outcome in ("000", "002"):
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    # Always record transaction details for GET polling lookup
    if transaction_id:
        with poll_counter_lock:
            if len(poll_counter) > 5000:
                keys_to_del = list(poll_counter.keys())[:1000]
                for k in keys_to_del:
                    poll_counter.pop(k, None)
            if transaction_id not in poll_counter:
                poll_counter[transaction_id] = 0

        with transaction_store_lock:
            if len(transaction_store) > 5000:
                keys_to_del = list(transaction_store.keys())[:1000]
                for k in keys_to_del:
                    transaction_store.pop(k, None)
            debtor_info_dict = {}
            if payload.debtor and payload.debtor.debtorAccount:
                if payload.debtor.debtorAccount.iban:
                    debtor_info_dict["iban"] = payload.debtor.debtorAccount.iban
                if payload.debtor.debtorAccount.accountIdentifier:
                    debtor_info_dict["accountIdentifier"] = payload.debtor.debtorAccount.accountIdentifier
            transaction_store[transaction_id] = {
                "transactionType": trx_type,
                "merchantTrxId": merchant_trx_id if merchant_trx_id else "N/A",
                "debtorAccount": debtor_info_dict
            }

    resp_headers = make_response_headers(headers, response_payload=resp_body)
    send_traffic_update(
        "/payments/verify-debtor-account", "POST", req_json, resp_body, 
        str(status_code), elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 2d. GET Poll Verify Debtor Account
# ---------------------------------------------------------
@app.get("/payments/verify-debtor-account")
async def get_verify_debtor_account(
    request: Request,
    transactionId: Optional[str] = None
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    raw_headers = dict(request.headers)

    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")
    poll_success_count = int(config.Config.get("server", "poll_success_count", default=3))

    if random_response:
        response_mode = select_random_response("GET")
    else:
        response_mode = config.Config.get("server", "get_response_mode", default="200 - 000")

    response_mode = normalize_get_mode(response_mode)

    corr_id = raw_headers.get("x-idempotency-key", "N/A")
    msg_id = transactionId if transactionId else "N/A"

    current_poll = 0
    if transactionId:
        with poll_counter_lock:
            if transactionId in poll_counter:
                poll_counter[transactionId] += 1
                current_poll = poll_counter[transactionId]
            else:
                poll_counter[transactionId] = 1
                current_poll = 1

    if delay > 0:
        await asyncio.sleep(delay)

    resp_headers = make_response_headers(raw_headers)
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/payments/verify-debtor-account", "GET", {"transactionId": transactionId}, None, 
            "TIMEOUT", elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    if response_mode.startswith("200"):
        if current_poll < poll_success_count:
            status_code = 202
            outcome = "002"
            error_msg = ""
        else:
            status_code = 200
            outcome = "000"
            error_msg = ""
    else:
        parts = response_mode.split(" - ")
        status_code = int(parts[0])
        if len(parts) > 1:
            outcome = parts[1]
            error_msg = parts[2] if len(parts) > 2 else ""
        else:
            if status_code in (200, 202):
                outcome = "000" if status_code == 200 else "002"
                error_msg = ""
            else:
                err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Polling Error"))
                outcome = err_info[0]
                error_msg = err_info[1]

    if status_code == 202:
        outcome = "002"

    # Retrieve debtor account metadata
    debtor_info = {}
    with transaction_store_lock:
        if transactionId and transactionId in transaction_store:
            debtor_info = transaction_store[transactionId].get("debtorAccount", {})
        elif transaction_store:
            latest_tx = list(transaction_store.values())[-1]
            debtor_info = latest_tx.get("debtorAccount", {})

    debtor_iban = debtor_info.get("iban")
    debtor_acc_id = debtor_info.get("accountIdentifier")

    auth_id = f"authId{random.randint(1000000000, 9999999999)}"

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
    }
    if status_code in (200, 202):
        resp_body["authorizationID"] = auth_id
        acc_obj = {}
        if debtor_iban:
            acc_obj["iban"] = debtor_iban
        if debtor_acc_id:
            acc_obj["accountIdentifier"] = debtor_acc_id
        if not acc_obj:
            acc_obj["iban"] = "AE2900078115245785609"
        resp_body["debtorAccount"] = acc_obj

    if status_code in (200, 202) and outcome in ("000", "002"):
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    resp_headers = make_response_headers(raw_headers, response_payload=resp_body)
    send_traffic_update(
        "/payments/verify-debtor-account", "GET", {"transactionId": transactionId}, resp_body, 
        str(status_code), elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 1e. POST SCT Initiation V2
# ---------------------------------------------------------
@app.post("/payments/sct-initiation")
async def sct_initiation_v2(
    request: Request,
    payload: SCTInitiationRequestV2,
    headers: dict = Depends(validate_debtor_account_headers)
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    req_json = payload.dict(by_alias=True)
    transaction_id = payload.payment.transactionId
    merchant_trx_id = payload.payment.merchantTrxId
    trx_type = payload.payment.transactionType

    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")

    # Determine POST Response Mode
    override_mode = (
        check_last_6_digits(getattr(payload, 'reason', None)) or
        check_last_6_digits(payload.payment.reason if getattr(payload, 'payment', None) else None) or
        check_last_6_digits(payload.merchant.merchantName if getattr(payload, 'merchant', None) else None) or
        check_last_6_digits(payload.buyer.name if getattr(payload, 'buyer', None) else None) or
        check_last_6_digits(
            payload.creditorAccount.creditorName if getattr(payload, 'creditorAccount', None) else (
                payload.creditor.creditorAccount.creditorName if getattr(payload, 'creditor', None) and getattr(payload.creditor, 'creditorAccount', None) else None
            )
        ) or
        check_last_6_digits(
            payload.debtorAccount.debtorName if getattr(payload, 'debtorAccount', None) else (
                payload.debtor.debtorAccount.debtorName if getattr(payload, 'debtor', None) and getattr(payload.debtor, 'debtorAccount', None) else None
            )
        )
    )
    if override_mode:
        response_mode = override_mode
    elif random_response:
        response_mode = select_random_response("POST")
    else:
        response_mode = config.Config.get("server", "post_response_mode", default="201 - 000")

    response_mode = normalize_post_mode(response_mode)

    if delay > 0:
        await asyncio.sleep(delay)

    resp_headers = make_response_headers(headers)
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            "/payments/sct-initiation", "POST", req_json, None, 
            "TIMEOUT", elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    parts = response_mode.split(" - ")
    status_code = int(parts[0])
    if len(parts) > 1:
        outcome = parts[1]
        error_msg = parts[2] if len(parts) > 2 else ""
    else:
        if status_code in (201, 202):
            outcome = "000"
            error_msg = ""
        else:
            err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Simulated Error"))
            outcome = err_info[0]
            error_msg = err_info[1]

    if status_code == 202:
        outcome = "002"

    trn = f"trn{random.randint(100000000000, 999999999999)}" if (status_code in (201, 202) and outcome in ("000", "002")) else None

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
    }
    if trn and status_code == 201:
        resp_body["TRN"] = trn

    if status_code in (201, 202) and outcome in ("000", "002"):
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    # Always record transaction details for GET polling lookup
    if transaction_id:
        with poll_counter_lock:
            if len(poll_counter) > 5000:
                keys_to_del = list(poll_counter.keys())[:1000]
                for k in keys_to_del:
                    poll_counter.pop(k, None)
            if transaction_id not in poll_counter:
                poll_counter[transaction_id] = 0

        with transaction_store_lock:
            if len(transaction_store) > 5000:
                keys_to_del = list(transaction_store.keys())[:1000]
                for k in keys_to_del:
                    transaction_store.pop(k, None)
            transaction_store[transaction_id] = {
                "transactionType": trx_type,
                "merchantTrxId": merchant_trx_id if merchant_trx_id else "N/A",
                "trn": trn or f"trn{random.randint(100000000000, 999999999999)}"
            }

    resp_headers = make_response_headers(headers, response_payload=resp_body)
    send_traffic_update(
        "/payments/sct-initiation", "POST", req_json, resp_body, 
        str(status_code), elapsed_ms, headers["x-idempotency-key"], transaction_id, 0, headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 2e. GET Poll SCT Initiation V2
# ---------------------------------------------------------
@app.get("/payments/sct-initiation/{transactionId}")
async def get_sct_initiation_v2(
    request: Request,
    transactionId: Optional[str] = None
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    raw_headers = dict(request.headers)

    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")
    poll_success_count = int(config.Config.get("server", "poll_success_count", default=3))

    if random_response:
        response_mode = select_random_response("GET")
    else:
        response_mode = config.Config.get("server", "get_response_mode", default="200 - 000")

    response_mode = normalize_get_mode(response_mode)

    corr_id = raw_headers.get("x-idempotency-key", "N/A")
    msg_id = transactionId if transactionId else "N/A"

    current_poll = 0
    if transactionId:
        with poll_counter_lock:
            if transactionId in poll_counter:
                poll_counter[transactionId] += 1
                current_poll = poll_counter[transactionId]
            else:
                poll_counter[transactionId] = 1
                current_poll = 1

    if delay > 0:
        await asyncio.sleep(delay)

    resp_headers = make_response_headers(raw_headers)
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            f"/payments/sct-initiation/{transactionId if transactionId else ''}", "GET", None, None, 
            "TIMEOUT", elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    if response_mode.startswith("200"):
        if current_poll < poll_success_count:
            status_code = 202
            outcome = "002"
            error_msg = ""
        else:
            status_code = 200
            outcome = "000"
            error_msg = ""
    else:
        parts = response_mode.split(" - ")
        status_code = int(parts[0])
        if len(parts) > 1:
            outcome = parts[1]
            error_msg = parts[2] if len(parts) > 2 else ""
        else:
            if status_code in (200, 202):
                outcome = "000" if status_code == 200 else "002"
                error_msg = ""
            else:
                err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Polling Error"))
                outcome = err_info[0]
                error_msg = err_info[1]

    if status_code == 202:
        outcome = "002"

    trx_type = "P6IN"
    resolved_merchant_trx_id = "N/A"
    resolved_trn = None
    with transaction_store_lock:
        if transactionId and transactionId in transaction_store:
            trx_type = transaction_store[transactionId].get("transactionType", "P6IN")
            resolved_merchant_trx_id = transaction_store[transactionId].get("merchantTrxId", "N/A")
            resolved_trn = transaction_store[transactionId].get("trn")
        elif transaction_store:
            latest_tx = list(transaction_store.values())[-1]
            trx_type = latest_tx.get("transactionType", "P6IN")
            resolved_merchant_trx_id = latest_tx.get("merchantTrxId", "N/A")
            resolved_trn = latest_tx.get("trn")

    if not resolved_trn:
        resolved_trn = f"trn{random.randint(100000000000, 999999999999)}"

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
    }
    if status_code in (200, 201, 202):
        resp_body["TRN"] = resolved_trn

    if status_code in (200, 202) and outcome in ("000", "002"):
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    resp_headers = make_response_headers(raw_headers, response_payload=resp_body)
    send_traffic_update(
        f"/payments/sct-initiation/{transactionId if transactionId else ''}", "GET", None, resp_body, 
        str(status_code), elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)

    if status_code in (200, 202) and outcome in ("000", "002"):
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    send_traffic_update(
        f"/payments/sct-initiation/{transactionId}", "GET", None, resp_body, 
        str(status_code), elapsed_ms, corr_id, msg_id, current_poll, raw_headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


# ---------------------------------------------------------
# 3. DELETE Reserve
# ---------------------------------------------------------

@app.delete("/p2b/payments/reserve/{transactionId}")
@app.delete("/payments/reserve/{transactionId}")
async def delete_reserve(
    request: Request,
    transactionId: str
):
    global stats
    start_time = time.perf_counter()
    
    with stats_lock:
        stats["total"] += 1
        current_total = stats["total"]

    raw_headers = dict(request.headers)

    # Read configuration values
    delay = float(config.Config.get("server", "response_delay_seconds", default=0.0))
    random_response = config.Config.get("server", "random_response_enabled", default=False)
    timeout_mode = config.Config.get("server", "timeout_mode", default="Sleep")
    logging_enabled = config.Config.get("server", "logging_enabled", default=True)

    # Determine DELETE Response Mode
    if random_response:
        response_mode = select_random_response("DELETE")
    else:
        response_mode = config.Config.get("server", "delete_response_mode", default="200 - 022")

    response_mode = normalize_delete_mode(response_mode)

    corr_id = raw_headers.get("x-idempotency-key", "N/A")
    msg_id = transactionId

    # Idempotent deletion: remove transaction count state from dict without throwing error if absent
    with poll_counter_lock:
        existed = transactionId in poll_counter
        poll_counter.pop(transactionId, None)

    # Apply Delay non-blockingly
    if delay > 0:
        await asyncio.sleep(delay)

    # Initialize headers
    resp_headers = make_response_headers(raw_headers)

    # Log variables
    elapsed_ms = (time.perf_counter() - start_time) * 1000
    thread_id = threading.get_ident()

    # Handle Timeouts
    if response_mode in ("Timeout", "No Response"):
        with stats_lock:
            stats["errors"] += 1
        send_traffic_update(
            f"/payments/reserve/{transactionId}", "DELETE", None, None, 
            "TIMEOUT", elapsed_ms, corr_id, msg_id, 0, raw_headers, resp_headers
        )
        return await handle_timeout_and_no_response(request, delay, timeout_mode, response_mode)

    parts = response_mode.split(" - ")
    status_code = int(parts[0])
    if len(parts) > 1:
        outcome = parts[1]
        error_msg = parts[2] if len(parts) > 2 else ""
    else:
        # Backward compatibility fallback
        if status_code in (200, 202):
            outcome = "022"
            error_msg = ""
        else:
            err_info = ERROR_OUTCOMES.get(status_code, ("999", "Unknown Delete Error"))
            outcome = err_info[0]
            error_msg = err_info[1]

    # Look up transaction metadata from POST request
    trx_type = "P613"
    resolved_merchant_trx_id = "N/A"
    resolved_auth_id = f"authId{random.randint(1000000000, 9999999999)}"

    with transaction_store_lock:
        if transactionId and transactionId in transaction_store:
            trx_type = transaction_store[transactionId].get("transactionType", "P613")
            resolved_merchant_trx_id = transaction_store[transactionId].get("merchantTrxId", "N/A")
            resolved_auth_id = transaction_store[transactionId].get("authorisationId", resolved_auth_id)
        elif transaction_store:
            latest_tx = list(transaction_store.values())[-1]
            trx_type = latest_tx.get("transactionType", "P613")
            resolved_merchant_trx_id = latest_tx.get("merchantTrxId", "N/A")
            resolved_auth_id = latest_tx.get("authorisationId", resolved_auth_id)

    resp_body = {
        "outcome": outcome,
        "errorMsg": error_msg,
        "transactionType": trx_type,
        "merchantTrxId": resolved_merchant_trx_id,
        "authorisationId": resolved_auth_id
    }

    if status_code in (200, 202) and outcome in ("022", "023", "024", "025", "000"):
        with stats_lock:
            stats["processed"] += 1
    else:
        with stats_lock:
            stats["errors"] += 1

    # Periodic logging handles output

    resp_headers = make_response_headers(raw_headers, response_payload=resp_body)
    send_traffic_update(
        f"/payments/reserve/{transactionId}", "DELETE", None, resp_body, 
        str(status_code), elapsed_ms, corr_id, msg_id, 0, raw_headers, resp_headers
    )

    return JSONResponse(status_code=status_code, content=resp_body, headers=resp_headers)


class FastAPIServerEngine:
    def __init__(self, host, port):
        self.host = host
        self.port = int(port)
        self.server = None
        self.thread = None

    def start(self):
        ssl_enabled = config.Config.get("server", "ssl_enabled", default=False)
        ssl_kwargs = {}
        if ssl_enabled:
            ssl_certfile = config.Config.get("server", "ssl_certfile", default="")
            ssl_keyfile = config.Config.get("server", "ssl_keyfile", default="")
            ssl_ca_certs = config.Config.get("server", "ssl_ca_certs", default="")
            ssl_cert_reqs = config.Config.get("server", "ssl_cert_reqs", default=2)

            if ssl_certfile and os.path.exists(ssl_certfile):
                ssl_kwargs["ssl_certfile"] = ssl_certfile
            if ssl_keyfile and os.path.exists(ssl_keyfile):
                ssl_kwargs["ssl_keyfile"] = ssl_keyfile
            if ssl_ca_certs and os.path.exists(ssl_ca_certs):
                ssl_kwargs["ssl_ca_certs"] = ssl_ca_certs
                ssl_kwargs["ssl_cert_reqs"] = int(ssl_cert_reqs)

            logger.info("SSL/TLS and mTLS configuration applied to Uvicorn server engine.")

        # Allow reusing address for quick restarts during testing
        config_obj = uvicorn.Config(app, host=self.host, port=self.port, log_level="warning", loop="asyncio", **ssl_kwargs)
        self.server = uvicorn.Server(config_obj)
        
        # Run the server in a separate thread
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        protocol = "https" if ssl_enabled else "http"
        logger.info(f"FastAPI Server Engine started on {protocol}://{self.host}:{self.port}")

    def stop(self):
        if self.server:
            logger.info("FastAPI Server Engine stopping...")
            self.server.should_exit = True
            if self.thread and self.thread.is_alive():
                # Allow a brief moment for the thread to catch the exit signal
                time.sleep(0.5)
            logger.info("FastAPI Server Engine stopped.")
