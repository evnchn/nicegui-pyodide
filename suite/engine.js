import { loadPyodide } from "./pyodide/pyodide.mjs";
const post = (path, data) => fetch("/__engine/" + path, { method: "POST", body: JSON.stringify(data) });
try {
  const job = await (await fetch("/__engine/job")).json();
  if (job.design === "server") {
    await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    await navigator.serviceWorker.ready;
  }
  const py = await loadPyodide({ packages: ["pydantic-core", "orjson", "multidict", "markupsafe"] });
  const site = py.runPython("import site; site.getsitepackages()[0]");
  py.unpackArchive(await (await fetch("/__engine/site.zip")).arrayBuffer(), "zip", { extractDir: site });
  py.globals.set("job", py.toPy(job));
  await py.runPythonAsync("import in_browser; await in_browser.main(job)");
} catch (e) {
  console.error(e);
  await post("event", { kind: "crash", text: String(e.message || e) });
}
