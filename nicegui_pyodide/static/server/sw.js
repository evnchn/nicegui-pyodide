// Answers every request of this origin (below this file's folder) from the NiceGUI server that runs
// in the engine tab, see ../../server.py. The engine's own files still come from the network.
const ENGINE = new URL("__engine/", self.registration.scope).pathname;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith(ENGINE)) return;
  event.respondWith(askEngine(event.request, event.clientId));
});

async function askEngine(request, clientId) {
  // looked up on every request, because the browser may restart this worker and drop its state at any time
  const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  const engine = windows.find((client) => new URL(client.url).pathname.startsWith(ENGINE));
  if (!engine && request.mode === "navigate") {
    const { pathname, search } = new URL(request.url);
    return Response.redirect(`${ENGINE}?${encodeURIComponent(pathname + search)}`);
  }
  if (!engine) {
    const page = await self.clients.get(clientId);
    page?.navigate(page.url); // which starts a new server there, see above
    return new Response("The tab running the NiceGUI server is closed.", { status: 503 });
  }
  const body = ["GET", "HEAD"].includes(request.method) ? null : await request.arrayBuffer();
  const { port1, port2 } = new MessageChannel();
  return new Promise((resolve) => {
    let stream;
    // Chrome does not abort the requests of a page that was left, so look whether it is still there
    const watch = clientId && request.mode !== "navigate" && setInterval(async () => {
      if (await self.clients.get(clientId)) return;
      clearInterval(watch);
      port1.postMessage("disconnect");
    }, 100);
    port1.onmessage = ({ data }) => {
      if (data.status) {
        const hasBody = ![101, 204, 205, 304].includes(data.status) && request.method !== "HEAD";
        const source = { start: (controller) => (stream = controller), cancel: () => port1.postMessage("disconnect") };
        const { status, statusText } = data;
        const headers = new Headers(data.headers);
        resolve(new Response(hasBody ? new ReadableStream(source) : null, { status, statusText, headers }));
      } else if (data.chunk) stream?.enqueue(data.chunk);
      else {
        clearInterval(watch);
        if (data.broken) stream?.error(new Error("The server failed while sending this response."));
        else stream?.close();
      }
    };
    request.signal.addEventListener("abort", () => port1.postMessage("disconnect"));
    const { method, url, headers } = request;
    const navigate = request.mode === "navigate";
    const fromEngine = clientId === engine.id;
    engine.postMessage({ method, url, headers: [...headers], body, navigate, fromEngine }, [port2]);
  });
}
