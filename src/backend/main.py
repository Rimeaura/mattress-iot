import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.amqp import start_amqp_consumer
from backend.derive import start_deriver
from backend.pregen import start as start_report_pregen
from backend.routers.api import router as api_router
from backend.routers.iot import router as iot_router

logger = logging.getLogger("iot.main")

# 默认 INFO 只留异常与状态变化；需要逐条上报明细联调时设 LOG_LEVEL=DEBUG
_log_level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").strip().upper(), logging.INFO)
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 配置了 AMQP_* 环境变量才会真正连华为云，否则只打一条告警
    start_amqp_consumer()
    # 后台把原始床体读数加工成在床状态、体动片段和告警区间
    start_deriver()
    # 每天固定时刻预生成夜间报告，白天请求直接命中缓存，不受模型限流影响
    start_report_pregen()
    yield


app = FastAPI(title="IoT Backend", lifespan=lifespan)

# 前端独立端口部署时必须放开跨域，默认允许所有来源，可用 CORS_ORIGINS 收窄
_origins = [item.strip() for item in os.getenv("CORS_ORIGINS", "*").split(",") if item.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(iot_router)
app.include_router(api_router)

# 生产模式下由后端直接托管前端构建产物（frontend/dist），单端口即可访问。
# 开发期 dist 不存在时不挂载，前端仍走 Vite 5173 代理。
_frontend_dist = Path(
    os.getenv(
        "FRONTEND_DIST",
        str(Path(__file__).resolve().parents[2] / "frontend" / "dist"),
    )
)
if _frontend_dist.is_dir():
    _assets_dir = _frontend_dist / "assets"
    if _assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str):
        """静态文件优先，其余路径回退 index.html（支持前端 history 路由刷新）。"""
        if full_path.startswith(("api/", "iot/")):
            raise HTTPException(status_code=404, detail="Not Found")
        target = _frontend_dist / full_path
        if full_path and target.is_file():
            return FileResponse(target)
        return FileResponse(_frontend_dist / "index.html")


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """把 HTTPException 统一成 {code, message, data}。"""
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.status_code, "message": str(exc.detail), "data": None},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """参数校验失败统一返回 400 与可读提示。"""
    errors = exc.errors()
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.get("loc", ()))
        message = f"参数校验失败: {location} {first.get('msg', '')}".strip()
    else:
        message = "参数校验失败"
    return JSONResponse(
        status_code=400,
        content={"code": 400, "message": message, "data": None},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """兜底异常：记录堆栈到后端日志，返回统一的 500 响应体。

    注意：debug=True 时 Starlette 会直接返回调试页，本处理器不生效，
    部署时必须保持 debug=False。
    """
    logger.exception("未处理异常: %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"code": 500, "message": "服务器内部错误", "data": None},
    )
