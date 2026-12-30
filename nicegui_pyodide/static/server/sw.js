// Answers every request of this origin (below this file's folder) from the NiceGUI server that runs
// in the engine tab, see ../../server.py. The engine's own files still come from the network.
const ENGINE = new URL("__engine/", self.registration.scope).pathname;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("message", (event) => event.ports[0].postMessage(event.source.id));
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith(ENGINE)) return;
  event.respondWith(askEngine(event.request, event.clientId));
});

async function askEngine(request, clientId) {
  // looked up on every request, because the browser may restart this worker and drop its state at any time
  const { held } = await navigator.locks.query();
  const id = held.find((lock) => lock.name.startsWith("nicegui-engine "))?.name.split(" ")[1];
  const engine = id && (await self.clients.get(id));
  if (!engine && request.mode === "navigate") {
    const { pathname, search } = new URL(request.url);
    return Response.redirect(`${ENGINE}?${encodeURIComponent(pathname + search)}`);
  }
  if (!engine) {
    const page = await self.clients.get(clientId);
    // which starts a new server there, see above; but not the engine itself, for whose icon Firefox asks before it has started
    if (page && !new URL(page.url).pathname.startsWith(ENGINE)) page.navigate(page.url);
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
    }, 20); // before a reloaded page connects
    port1.onmessage = ({ data }) => {
      if (data.status) {
        const hasBody = ![101, 204, 205, 304].includes(data.status) && request.method !== "HEAD";
        const cancel = () => {
          stream = null;
          clearInterval(watch);
          port1.postMessage("disconnect");
        };
        const source = { start: (controller) => (stream = controller), cancel };
        const { status, statusText } = data;
        const headers = new Headers(data.headers);
        resolve(new Response(hasBody ? new ReadableStream(source) : null, { status, statusText, headers }));
      } else if (data.chunk) stream?.enqueue(data.chunk);
      else {
        clearInterval(watch);
        stream?.close();
      }
    };
    request.signal.addEventListener("abort", () => port1.postMessage("disconnect"));
    const { method, url, headers } = request;
    const navigate = request.mode === "navigate";
    const fromEngine = clientId === engine.id;
    engine.postMessage({ method, url, headers: [...headers], body, navigate, fromEngine }, [port2]);
  });
}
