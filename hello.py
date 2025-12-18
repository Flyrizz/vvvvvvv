from aiohttp import web
import os

async def health(_request):
    return web.json_response({"ok": True, "service": "hello", "port": int(os.getenv("PORT", "8080"))})

async def root(_request):
    return web.Response(text="Hello from Railway! ✅\n")

def main():
    app = web.Application()
    app.router.add_get("/", root)
    app.router.add_get("/health", health)
    port = int(os.getenv("PORT", "8080"))
    web.run_app(app, host="0.0.0.0", port=port)

if __name__ == "__main__":
    main()
