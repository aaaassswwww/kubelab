from fastapi import FastAPI

app = FastAPI(title="KubeLab Inventory Service")


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "inventory"}
