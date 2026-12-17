"""進入點：讀 .env，啟動 HTTP 服務。"""

def main() -> None:
    import uvicorn
    from dotenv import load_dotenv

    from .config import port

    load_dotenv()
    uvicorn.run("line_bot.app:create_app", factory=True, host="0.0.0.0", port=port())
