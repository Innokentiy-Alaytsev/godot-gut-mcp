<!-- mcp-name: io.github.DiegoBr4nd/godot-gut-mcp -->
# Godot GUT MCP

[English](README.en.md) | [Español](README.md)

Servidor MCP que permite a asistentes de IA (Claude, Cursor, etc.) ejecutar las
pruebas unitarias de tu proyecto Godot con [GUT](https://github.com/bitwes/Gut)
y leer los resultados de forma estructurada. Está pensado para el ciclo
"la IA escribe código -> ejecuta los tests -> lee los fallos -> corrige".

## Requisitos

- Python 3.10 o superior
- Godot 4.x
- [GUT 9.5.0+](https://github.com/bitwes/Gut) instalado en tu proyecto
  (`res://addons/gut/`). Las versiones anteriores de GUT se siguen intentando,
  pero las ejecuciones devuelven `gut_version_warning` porque sus resultados
  pueden estar incompletos o no ser interpretables.

## Instalación

```bash
pip install godot-gut-mcp
```

## Configuración en Claude Desktop

Añade esto a tu archivo `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "godot-gut": {
      "command": "uv",
      "args": ["run", "--with", "godot-gut-mcp", "godot-gut-mcp"],
      "env": {
        "GODOT_PATH": "C:/ruta/a/godot.exe",
        "GODOT_PROJECT_PATH": "C:/ruta/a/tu/proyecto",
        "GODOT_MCP_TIMEOUT": "120"
      }
    }
  }
}
```

- `GODOT_PATH`: ruta al ejecutable de Godot.
- `GODOT_PROJECT_PATH`: ruta a la carpeta del proyecto (la que contiene
  `project.godot`).
- `GODOT_MCP_TIMEOUT`: tiempo de espera opcional por proceso, en segundos.
  Por defecto: `120`.

## Herramientas disponibles

| Herramienta | Qué hace |
|---|---|
| `import_project_resources` | Importa bajo demanda los recursos de Godot pendientes o modificados, opcionalmente en segundo plano |
| `run_all_tests` | Ejecuta toda la suite de pruebas y devuelve el resultado compacto |
| `run_test_file` | Ejecuta un archivo de pruebas concreto |
| `get_failures` | Devuelve las pruebas que fallaron en la última ejecución, sin volver a ejecutarlas |
| `run_godot` | Ejecuta Godot con una lista arbitraria de argumentos |
| `get_process_status` | Devuelve el estado de un proceso monitorizado |
| `wait_for_process` | Espera a que termine un proceso en segundo plano |
| `cancel_process` | Detiene un proceso monitorizado y sus procesos hijos |

## Importación de recursos

Godot debe importar los recursos de origen no nativos en
`res://.godot/imported/` antes de que el Resource Loader pueda cargarlos. Este
servidor **no** importa automáticamente, así que las ejecuciones de tests se
mantienen rápidas salvo que pidas una importación explícitamente. La importación
es manual y lenta: su coste escala con los recursos modificados y puede llegar a
varios minutos o más en proyectos grandes. Todos los procesos se terminan tras
`GODOT_MCP_TIMEOUT` (120 segundos por defecto), incluidas las importaciones en
segundo plano con `wait=false`. `GODOT_MCP_TIMEOUT` se configura en el entorno
del servidor MCP, no por llamada; si una importación se cancela por el tiempo de
espera, pide al usuario que lo aumente en lugar de reintentar (requiere reiniciar
el servidor).

Llama a `import_project_resources`, o usa `import_resources=true` en
`run_all_tests`, `run_test_file` o `run_godot`, solo cuando se
haya añadido o modificado un recurso importable desde la última importación:

- imágenes: `.png`, `.jpg`, `.jpeg`, `.webp`, `.svg`, `.tga`, `.bmp`, `.exr`,
  `.hdr`, `.dds`, `.ktx`
- audio: `.wav`, `.ogg`, `.mp3`
- fuentes: `.ttf`, `.ttc`, `.otf`, `.otc`, `.woff`, `.woff2`, `.fnt`
- modelos/escenas 3D: `.glb`, `.gltf`, `.fbx`, `.obj`, `.dae`, `.blend`
- vídeo: `.ogv`
- traducciones: `.csv`, `.po`

**No** importes por cambios en scripts `.gd`, escenas `.tscn`/`.scn`, recursos
`.tres`/`.res`, shaders `.gdshader`/`.gdshaderinc` ni datos
`.json`/`.txt`/`.cfg`. Godot los carga directamente; un archivo `.tscn` o `.gd`
nunca necesita importación por sí mismo. Una escena o script nuevo que
referencie un recurso importable sí requiere importar ese recurso. Importa
también cuando falte `.godot/imported/`. El mismo escaneo del editor actualiza
la caché global de clases, así que también puede resolver un `class_name` nuevo
que no se encuentre, aunque el archivo `.gd` en sí no se importe.

`import_project_resources` ejecuta `godot --headless --path <proyecto> --import`,
así que solo importa recursos pendientes o modificados. Es preferible llamarlo
una vez cuando varias ejecuciones necesiten los mismos recursos que activar la
opción en cada ejecución.

Usa `wait=false` para iniciar la importación en segundo plano. La herramienta
devuelve un `process_id` inmediatamente; consulta su estado con
`get_process_status`, espera con `wait_for_process` o detén el proceso con
`cancel_process`. El servidor serializa importaciones y ejecuciones de tests, así
que una importación en segundo plano bloquea los tests hasta que termine. Evita
iniciar `run_godot` durante una importación en segundo plano: no está serializado
y usa la misma caché `.godot`.

Comportamiento ante fallos: los tests continúan tras una importación con código
distinto de cero y lo reportan en `import` con `status: "failed"`; `run_godot` e
`import_project_resources` devuelven un error. Los timeouts y cancelaciones
detienen la ejecución.

## Control de procesos

Godot se inicia en un proceso independiente del sistema operativo mediante
`asyncio.create_subprocess_exec`. El servidor MCP sigue atendiendo peticiones
mientras se ejecutan las pruebas y monitoriza el proceso hijo hasta que termina,
se agota el tiempo de espera o se cancela.

`run_godot` acepta cualquier argumento de línea de comandos de Godot. La ruta
del proyecto de `GODOT_PROJECT_PATH` se añade como `--path` salvo que los
argumentos ya incluyan una. Usa `wait=false` para iniciar un proceso en segundo
plano y monitorizarlo con las herramientas de proceso anteriores. Usa
`--headless` y `--quit` para comandos no interactivos; de lo contrario, Godot
puede seguir ejecutándose hasta que expire el tiempo de espera.

### Progreso

Cuando el cliente MCP admite notificaciones de progreso, el servidor informa el
nombre de la operación, su estado y el número de tests completados, por ejemplo:

```text
GUT test suite: running - 12 tests completed
```

GUT no anuncia el número total de tests antes de ejecutarlos, así que el
servidor informa un contador en lugar de un porcentaje.

### Tiempo de espera

El tiempo de espera se aplica a cada proceso de Godot, incluido
`import_project_resources` y el paso de importación opcional solicitado con
`import_resources=true`. Cuando expira, el servidor termina el árbol de procesos
(en Windows con `taskkill /T /F`; en POSIX con `SIGKILL` al grupo de procesos) y
devuelve un error estructurado con el id del proceso, su estado, el código de
salida, la duración y el tiempo de espera.

## Ejemplo de respuesta

```json
{
  "status": "failed",
  "error": null,
  "summary": { "passing": 1, "failing": 1, "risky": 0, "pending": 1, "all_passed": false },
  "tests": {
    "failed": [
      {
        "file": "res://test/test_example.gd",
        "test": "test_suma_basica",
        "message": "expected to equal [2]: dos más dos debe ser cuatro",
        "line": 4
      }
    ],
    "risky": [],
    "pending": [
      {
        "file": "res://test/test_example.gd",
        "test": "test_suma_posterior",
        "message": "waiting for player"
      }
    ],
    "passed": { "res://test/test_example.gd": ["test_suma_ok"] }
  }
}
```

`get_failures` devuelve siempre un objeto con una única clave `failures`: una
lista de tests fallidos, `[]` cuando todas las pruebas pasaron y
`{"failures": null}` cuando no hay resultados o la ejecución en sí falló; en ese
caso usa el resultado de la herramienta de ejecución, que trae `error` y
`errors`.

En `orphans`, `source` es el script/nombre del nodo fugado tal como lo imprime
GUT; `test` es solo el ámbito que se estaba ejecutando cuando GUT detectó la
fuga, así que las fugas de autoloads pueden aparecer bajo cualquier test.

## Licencia

MIT
