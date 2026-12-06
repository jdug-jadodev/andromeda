"""Cliente HTTP tipado de la API local de la TV. Sin shell, sin texto libre."""
import json
import os
import threading
import urllib.request
import urllib.error

BASE = os.environ.get('TV_API_BASE', 'http://127.0.0.1:8770')
TOKEN = os.environ.get('TV_API_TOKEN', '')


class TVError(Exception):
    def __init__(self, kind, detail=''):
        super().__init__(kind)
        self.kind = kind      # 'auth' | 'param' | 'tv' | 'network'
        self.detail = detail


def _call(method, path, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header('Authorization', 'Bearer ' + TOKEN)
    if data:
        req.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise TVError('auth', 'token')
        if e.code == 400:
            raise TVError('param', e.read().decode())
        raise TVError('tv', e.read().decode())
    except TVError:
        raise
    except Exception as e:
        # RemoteDisconnected, timeouts, JSON roto: nunca debe tumbar al residente.
        raise TVError('network', str(e))


def status(timeout=10):
    return _call('GET', '/status', timeout=timeout)


def health(timeout=6):
    """Chequeo barato de encendido: no pide la app en primer plano."""
    return _call('GET', '/health', timeout=timeout)


def apps():
    return _call('GET', '/apps')


def inputs():
    return _call('GET', '/inputs')


def volume_state():
    return _call('GET', '/volume')


def power_on():
    # El WoL se envía en cuanto la API recibe la petición; la TV tarda 10-30s en
    # despertar. Bloquear el loop del backend esperando la confirmación deja
    # metrics.json viejo (el guard del worker mata llama-server a los 30s, y el
    # Monitor marca 'stale_monitor' a los 5s). Timeout corto: el WoL sale igual y
    # contestamos enseguida; la TV termina de encender sola.
    return _call('POST', '/power/on', {}, timeout=3)


def power_off():
    # Igual que power_on: timeout corto. Si la TV tarda en responder, bloquear el
    # loop del backend más de 5 s dispara 'stale_monitor' y mata al residente. La
    # orden sale igual; si la TV no responde contestamos error sin caernos.
    return _call('POST', '/power/off', {}, timeout=3)


def set_volume(level):
    return _call('POST', '/volume', {'level': level})


def bump_volume(delta):
    return _call('POST', '/volume', {'delta': delta})


def set_mute(mute):
    return _call('POST', '/volume', {'mute': bool(mute)})


def set_output(output):
    return _call('POST', '/audio', {'output': output})


def enforce_output():
    return _call('POST', '/audio', {'enforce': True})


def switch_input(input_id):
    return _call('POST', '/input', {'id': input_id})


def open_app(name=None, app_id=None, url=None):
    body = {k: v for k, v in (('name', name), ('id', app_id), ('url', url)) if v}
    return _call('POST', '/app', body)


def scene(name):
    return _call('POST', '/scene', {'name': name})


class TVPowerState:
    """Caché del encendido de la TV en un hilo aparte.

    El bucle de audio no puede esperar a la TV: una consulta puede tardar
    segundos y dejaría de procesar PCM. Mientras la TV esté encendida se
    desactiva la palabra clave, porque el micrófono está en la misma mesa y
    el audio de la película se cuela como si fuera una orden.
    """

    def __init__(self, interval=15.0, timeout=6.0):
        self.interval = interval
        self.timeout = timeout
        self.on = False
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    def start(self):
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name='tv-power')
                self._thread.start()
        return self

    def _run(self):
        while not self._stop.is_set():
            self.on = self._check()
            self._stop.wait(self.interval)

    def _check(self):
        try:
            return bool(health(timeout=self.timeout).get('reachable'))
        except TVError:
            return False

    def stop(self):
        self._stop.set()
