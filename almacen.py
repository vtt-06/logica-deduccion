"""Persistencia remota opcional de la memoria de FraLog.

La aplicación sigue funcionando con el archivo JSON local.  Si se define la
variable de entorno ``LOGICA_DB_URL`` (o ``DATABASE_URL``) con una cadena de
conexión de PostgreSQL, la memoria se guarda además en una tabla remota.  Así
los ejercicios no se pierden cuando Render reinicia o duerme el servicio.

No hay credenciales en el código: la cadena de conexión se lee del entorno y
nunca se escribe en los registros.
"""

import os
import sys
import threading
import time

ID = "principal"
TABLA = "fralog_memoria"

# Tras un fallo se deja de intentar durante unos segundos para no retrasar
# cada guardado si la base de datos está caída o se ha agotado la cuota.
ESPERA_TRAS_FALLO = 30.0

_FALLO = object()


class AlmacenRemoto:
    """Guarda toda la memoria como un documento JSONB en PostgreSQL."""

    def __init__(self, url):
        self.url = url
        self._lock = threading.Lock()
        self._con = None
        self._preparada = False
        self._error_hasta = 0.0

    def disponible(self):
        return time.monotonic() >= self._error_hasta

    def _conexion(self):
        if self._con is not None and not self._con.closed:
            return self._con
        import psycopg  # importación diferida: sin base de datos no hace falta
        # autocommit evita dejar transacciones abiertas entre peticiones.
        self._con = psycopg.connect(self.url, connect_timeout=5,
                                    autocommit=True)
        self._preparada = False
        return self._con

    def _cerrar(self):
        if self._con is not None:
            try:
                self._con.close()
            except Exception:
                pass
        self._con = None
        self._preparada = False

    def _preparar(self, con):
        if self._preparada:
            return
        with con.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS %s ("
                "id text PRIMARY KEY, "
                "datos jsonb NOT NULL, "
                "actualizado timestamptz NOT NULL DEFAULT now())" % TABLA)
        self._preparada = True

    def _operacion(self, funcion):
        """Ejecuta una operación reutilizando la conexión.

        Si la conexión estaba cerrada (por ejemplo, porque Neon ha dormido la
        base de datos) se reintenta una vez con una conexión nueva.
        """
        if not self.disponible():
            return _FALLO
        ultimo = None
        with self._lock:
            for _ in range(2):
                try:
                    con = self._conexion()
                    self._preparar(con)
                    return funcion(con)
                except Exception as exc:
                    ultimo = exc
                    self._cerrar()
        self._marcar_error(ultimo)
        return _FALLO

    def cargar(self):
        """Devuelve ``(éxito, documento)``.

        ``éxito`` distingue «la tabla está vacía» de «no se ha podido
        consultar», para no sobrescribir una memoria remota buena con una
        copia local incompleta.
        """

        def consultar(con):
            with con.cursor() as cur:
                cur.execute(
                    "SELECT datos FROM %s WHERE id = %%s" % TABLA, (ID,))
                fila = cur.fetchone()
            return fila[0] if fila else None

        resultado = self._operacion(consultar)
        if resultado is _FALLO:
            return False, None
        return True, resultado

    def guardar(self, datos):
        """Guarda el documento completo.  Devuelve True si lo consigue."""

        def escribir(con):
            from psycopg.types.json import Jsonb  # importación diferida
            with con.cursor() as cur:
                cur.execute(
                    "INSERT INTO %s (id, datos, actualizado) "
                    "VALUES (%%s, %%s, now()) "
                    "ON CONFLICT (id) DO UPDATE SET "
                    "datos = EXCLUDED.datos, actualizado = now()" % TABLA,
                    (ID, Jsonb(datos)))
            return True

        return self._operacion(escribir) is not _FALLO

    def _marcar_error(self, exc):
        self._error_hasta = time.monotonic() + ESPERA_TRAS_FALLO
        # Sólo el tipo de error: el mensaje podría contener la cadena de
        # conexión con la contraseña.
        nombre = type(exc).__name__ if exc is not None else "error"
        print("Aviso: no se pudo guardar o leer la memoria remota (%s)."
              % nombre, file=sys.stderr)


def crear_almacen():
    """Crea el almacén remoto si el entorno define una URL de PostgreSQL."""
    url = (os.environ.get("LOGICA_DB_URL")
           or os.environ.get("DATABASE_URL") or "").strip()
    if not url.startswith(("postgres://", "postgresql://")):
        return None
    return AlmacenRemoto(url)
