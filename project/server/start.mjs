// Transitional entrypoint for the already-installed Supervisor launcher.
// The process is replaced by Python; no Node HTTP server or worker runs here.
// New deployments can use deployment/run-platform-python.sh directly.
import { fileURLToPath } from 'node:url';
const python = fileURLToPath(new URL('../.venv/bin/python', import.meta.url));
if (typeof process.execve !== 'function') throw new Error('Use .venv/bin/python -m backend, or Node >=22.15 for the installed launcher');
process.execve(python, [python, '-m', 'backend'], process.env);
