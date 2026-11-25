from fastapi import FastAPI

app = FastAPI(title="KubeLab Product Service")


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "product"}
