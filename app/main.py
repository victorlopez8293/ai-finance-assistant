from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from pathlib import Path

from app.plaid_service import get_plaid_status
from app.plaid_client import create_link_token, exchange_public_token

app = FastAPI()
@app.get("/", response_class=HTMLResponse)
def index():
    html_file = Path(__file__).parent / "templates" / "index.html"
    return html_file.read_text()

@app.get("/plaid-status")
def plaid_status():
    return get_plaid_status()

@app.get("/create-link-token")
def link_token():
    return create_link_token()
@app.post("/exchange-public-token")
async def exchange_token(request: Request):

    data = await request.json()

    return exchange_public_token(
        data["public_token"]
    )