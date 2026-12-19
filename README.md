# Bot de alertas · Pools HYPE/UBTC

Vigila tus pools de HyperEVM y te avisa por Telegram. **Solo lee la blockchain**: no tiene claves privadas ni puede mover fondos.

## Qué hace

| Cada 10 minutos | Cada día a las 20:00 (los domingos, con el bloque «Domingo de cosecha») |
|---|---|
| Avisa si el ratio HYPE/UBTC cruza los niveles de `config.toml` (hoy 0,00143 · 0,00139 · 0,00129 · 0,00122 · 0,00115 · 0,00107), con la acción a tomar | Resumen: ratio, precios, estado de cada posición, valor y comisiones pendientes |
| Avisa si una posición entra o sale de rango (con margen anti-repetición: si el ratio oscila justo en el borde, no repite el aviso) | |
| Avisa cuando el Táctico lleva más de 3 días fuera de rango o el Núcleo más de 7 | |
| Avisa si UBTC se separa de BTC más de un 1 % | |

## Instalación (unos 15 minutos)

### 1. Crea el bot de Telegram

1. En Telegram, habla con **@BotFather** → `/newbot` → guarda el **token**.
2. Escribe cualquier mensaje a tu bot nuevo.
3. Habla con **@userinfobot** → guarda tu **chat ID** (un número).

### 2. Crea el repositorio en GitHub

1. En github.com: **New repository** → nombre `alertas-pools` → **Public** → Create.
   - Público = minutos de GitHub Actions gratis e ilimitados. Tus wallets y el token van en *Secrets*, que nadie puede ver.
2. Pulsa **uploading an existing file** y sube `alerta_pools.py`, `config.toml` y `README.md`.
3. Para el workflow: **Add file → Create new file**, escribe como nombre
   `.github/workflows/alertas.yml` y pega el contenido del fichero `alertas.yml`. Pulsa **Commit**.

### 3. Añade los secretos

En el repositorio: **Settings → Secrets and variables → Actions → New repository secret**. Crea estos cinco (nombre exacto):

| Nombre | Valor |
|---|---|
| `TELEGRAM_TOKEN` | El token de @BotFather |
| `TELEGRAM_CHAT_ID` | Tu chat ID |
| `WALLET_NUCLEO` | Dirección pública (0x…) de la wallet del Núcleo |
| `WALLET_TACTICO` | Dirección pública de la wallet del Táctico |
| `WALLET_ACUMULACION` | Dirección pública de la wallet de Acumulación |

⚠️ Solo direcciones públicas. **Nunca** una clave privada ni una frase semilla.

### 4. Prueba

1. Pestaña **Actions** → si pide permiso, pulsa *I understand… enable them*.
2. Elige **Alertas pools HYPE-UBTC** → **Run workflow** → modo `test` → Run.
3. En 1 minuto recibirás en Telegram:
   - Un mensaje de prueba con dos comprobaciones (✅ HyperSwap y ✅ Project X).
   - El resumen con tus tres posiciones.

Si una comprobación sale con ⚠️, avisa a Claude con el mensaje exacto.

A partir de aquí funciona solo.

## Ajustes: `config.toml`

Todo lo que puedes querer cambiar está en **`config.toml`** (en la raíz del repositorio). No hace falta tocar `alerta_pools.py`.

- **Niveles de alerta** (`[[nivel]]`): valor, dirección (`"sube"` / `"baja"`) y texto de acción. **Actualízalos cada vez que recoloques posiciones.**
- **Estrategias** (`[[estrategia]]`): días fuera de rango antes de avisar de recolocar.
- **General**: objetivo mensual, umbral de paridad UBTC/BTC y margen anti-repetición.

Cómo editarlo:
1. En GitHub, abre `config.toml` → lápiz ✏️ → cambia los valores → **Commit changes**.
2. Decimales con **punto** (`0.00139`) y textos **entre comillas**.
3. Lanza el bot en modo `test`: te enviará por Telegram los niveles que ha leído.

Si te equivocas, el bot te avisa por Telegram (una sola vez) indicando la línea o el nivel con el error, y deja de vigilar hasta que lo corrijas. Cuando lo arreglas, te confirma que vuelve a funcionar. Los niveles nuevos se memorizan en silencio en la primera ejecución y avisan a partir de ahí.

## Programación (cron-job.org)

El cron interno de GitHub no funcionaba de forma fiable, así que el bot se lanza desde **cron-job.org**, que llama a la API de GitHub:

- URL: `https://api.github.com/repos/Bierzux/<repositorio>/actions/workflows/alertas.yml/dispatches` · método `POST`
- Cabeceras: `Authorization: Bearer <token>` · `Accept: application/vnd.github+json` · `X-GitHub-Api-Version: 2022-11-28` · `User-Agent: cron-alertas`
- Cronjob 1, cada 10 minutos: body `{"ref":"main","inputs":{"modo":"check"}}`
- Cronjob 2, cada día a las 20:00 (Europe/Madrid): body `{"ref":"main","inputs":{"modo":"resumen"}}`
- Token: fine-grained, solo este repositorio, permiso *Actions: Read and write*. **Tiene fecha de caducidad: renuévalo antes y actualiza la cabecera en los dos cronjobs.**

La versión del workflow con el cron de GitHub está guardada en `backup/alertas-con-cron.yml`.

## Bueno saber

- **Workflow de solo lectura**: tiene permiso `contents: read` y no escribe nada en el repositorio. Ya no hace falta el «latido mensual» (GitHub solo desactiva los workflows con cron, y este se lanza desde cron-job.org); puedes borrar `latido.txt` si existe.
- **Lecturas parciales**: si falla la lectura de un DEX en una wallet, el bot conserva el estado de esas posiciones (incluidos los días fuera de rango) y lo indica en el resumen. Si dura ~1 hora, te avisa por Telegram.
- **Días fuera de rango**: se cuentan desde la salida real del rango. Solo se ponen a cero si la posición vuelve a entrar con claridad (más allá del margen anti-repetición).

- **Primera ejecución**: memoriza el estado actual sin enviar alertas; avisa a partir de los cambios siguientes.
- **Fallos**: si no puede leer datos durante ~1 hora seguida, te avisa por Telegram.
- **Posiciones**: detecta solas las posiciones HYPE/UBTC abiertas en HyperSwap y Project X de cada wallet. Si cierras una y abres otra, la nueva aparece sola.
