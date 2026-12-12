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
- [GUT 9.x](https://github.com/bitwes/Gut) instalado en tu proyecto
  (`res://addons/gut/`)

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
| `run_all_tests` | Ejecuta toda la suite de pruebas y devuelve un resumen estructurado |
| `run_test_file` | Ejecuta un archivo de pruebas concreto |
| `get_failures` | Devuelve solo las pruebas que fallaron, con el mensaje y la línea del error |
| `run_godot` | Ejecuta Godot con una lista arbitraria de argumentos |
| `get_process_status` | Devuelve el estado y la salida reciente de un proceso monitorizado |
| `wait_for_process` | Espera a que termine un proceso en segundo plano |
| `cancel_process` | Detiene un proceso monitorizado y sus procesos hijos |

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

El tiempo de espera se aplica a cada proceso de Godot, incluido el paso de
importación del proyecto. Cuando expira, el servidor termina el árbol de
procesos (en Windows con `taskkill /T /F`; en POSIX con `SIGKILL` al grupo de
procesos) y devuelve un error estructurado con el nombre de la operación, el
valor del tiempo de espera, la duración y la salida capturada.

## Ejemplo de respuesta

```json
{
  "summary": { "passing": 1, "failing": 1, "all_passed": false },
  "tests": [
    {
      "test": "test_suma_basica",
      "status": "failed",
      "message": "expected to equal [2]: dos más dos debe ser cuatro",
      "line": 4
    }
  ]
}
```

## Licencia

MIT
