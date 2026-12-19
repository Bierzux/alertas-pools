#!/usr/bin/env python3
"""
Alertas de pools HYPE/UBTC (HyperEVM) por Telegram.

Qué vigila:
  1. Ratio HYPE/UBTC (UBTC por cada HYPE) leído del contrato del pool.
  2. Paridad UBTC/BTC (Hyperliquid).
  3. Posiciones de 3 wallets (Núcleo, Táctico, Acumulación): entrada/salida
     de rango, días fuera de rango, valor y comisiones pendientes.
  4. Resumen diario.

No necesita librerías externas (solo Python 3.11+).
Los niveles, estrategias y objetivos se configuran en config.toml.
No firma transacciones ni usa claves privadas: solo LEE la blockchain.

Variables de entorno (en GitHub van como "Secrets"):
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
  WALLET_NUCLEO, WALLET_TACTICO, WALLET_ACUMULACION
  MODO = check | resumen | test        (lo pone el workflow)
  STATE_FILE = ruta del fichero de estado (por defecto estado.json)
"""

import json
import re
import tomllib
import math
import os
import sys
import time
import html
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# ═══════════════════════════════ CONFIGURACIÓN ═══════════════════════════════
# Puedes editar esta sección sin tocar el resto.

RPC_URL = "https://rpc.hyperliquid.xyz/evm"          # RPC oficial de HyperEVM
HL_API = "https://api.hyperliquid.xyz/info"          # API pública de Hyperliquid

WHYPE = "0x5555555555555555555555555555555555555555"
UBTC = "0x9fdbda0a5e284c32744d2f17ee5c74b284993463"

# Pool de referencia para el ratio (HyperSwap V3 WHYPE/UBTC 0,3 %)
POOL_REFERENCIA = "0x3a36b04bcc1d5e2e303981ef643d2668e00b43e7"

# Gestores de posiciones (NFT) de cada DEX. Se comprueban solos al arrancar
# (modo test): si alguno no cuadra, el script te lo dirá por Telegram.
POSITION_MANAGERS = {
    "HyperSwap": "0x6eDA206207c09e5428F281761DdC0D300851fBC8",
    "Project X": "0xeaD19AE861c29bBb2101E834922B2FEee69B9091",
}

FALLOS_PARA_AVISAR = 6      # avisa si falla 6 ejecuciones seguidas (~1 h)
ZONA = ZoneInfo("Europe/Madrid")

# Lo que el usuario ajusta (niveles, estrategias, objetivos) vive en config.toml.
# Estos valores se rellenan al arrancar con cargar_config().
ESTRATEGIAS = {}            # nombre -> (secret de la wallet, días para recolocar o None)
NIVELES = []                # [{"nivel": float, "dir": "up"/"down", "accion": str}]
HISTERESIS = 0.002
DEPEG_ALERTA = 0.01
DEPEG_RESET = 0.005
OBJETIVO_SEMANAL_USD = 1500 * 12 / 52

# ═════════════════════════════════════════════════════════════════════════════

SEL = {
    "slot0": "0x3850c7bd",
    "token0": "0x0dfe1681",
    "token1": "0xd21220a7",
    "fee": "0xddca3f43",
    "decimals": "0x313ce567",
    "balanceOf": "0x70a08231",
    "tokenOfOwnerByIndex": "0x2f745c59",
    "positions": "0x99fbab88",
    "factory": "0xc45a0155",
    "getPool": "0x1698ee82",
    "collect": "0xfc6f7865",
}
MAX_U128 = (1 << 128) - 1
Q96 = 1 << 96


# ─────────────────────────────── configuración ───────────────────────────────

class ConfigError(Exception):
    pass


def cargar_config(path):
    """Lee y valida config.toml. Lanza ConfigError con un mensaje claro."""
    global ESTRATEGIAS, NIVELES, HISTERESIS, DEPEG_ALERTA, DEPEG_RESET, OBJETIVO_SEMANAL_USD
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"No encuentro {path}. Súbelo a la raíz del repositorio.")
    except tomllib.TOMLDecodeError as e:
        m = re.search(r"line (\d+)", str(e))
        linea = f"en la línea {m.group(1)}" if m else "(no sé en qué línea)"
        raise ConfigError(f"config.toml tiene un error de formato {linea}. Lo más habitual: "
                          "decimal con coma en vez de punto (0,00139 → 0.00139) "
                          "o un texto sin comillas.")

    errores = []
    g = cfg.get("general", {})

    def numero(dic, clave, defecto, donde, minimo=None, maximo=None):
        v = dic.get(clave, defecto)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            errores.append(f"{donde}: «{clave}» debe ser un número (con punto decimal), no {v!r}")
            return defecto
        if (minimo is not None and v < minimo) or (maximo is not None and v > maximo):
            errores.append(f"{donde}: «{clave}» = {v} está fuera de lo razonable ({minimo} – {maximo})")
        return v

    obj = numero(g, "objetivo_mensual_usd", 1500, "[general]", 0, 1_000_000)
    depeg = numero(g, "depeg_alerta_pct", 1.0, "[general]", 0.1, 20)
    hist = numero(g, "histeresis_pct", 0.2, "[general]", 0, 5)

    estr = {}
    for i, e in enumerate(cfg.get("estrategia", []), 1):
        donde = f"estrategia nº {i}"
        nombre = e.get("nombre")
        secret = e.get("wallet_secret")
        if not isinstance(nombre, str) or not nombre.strip():
            errores.append(f"{donde}: falta «nombre» entre comillas")
            continue
        if not isinstance(secret, str) or not secret.strip():
            errores.append(f"{donde} ({nombre}): falta «wallet_secret» entre comillas")
            continue
        dias = numero(e, "dias_para_recolocar", 0, f"{donde} ({nombre})", 0, 365)
        if nombre in estr:
            errores.append(f"{donde}: la estrategia «{nombre}» está repetida")
        estr[nombre] = (secret.strip(), dias if dias else None)
    if not estr:
        errores.append("No hay ninguna estrategia: falta al menos un bloque [[estrategia]]")

    niveles, vistos = [], set()
    for i, n in enumerate(cfg.get("nivel", []), 1):
        donde = f"nivel nº {i}"
        v = numero(n, "valor", None, donde, 0.0001, 0.01)
        d = str(n.get("direccion", "")).strip().lower()
        d = {"sube": "up", "up": "up", "baja": "down", "down": "down"}.get(d)
        if d is None:
            errores.append(f"{donde} ({v}): «direccion» debe ser \"sube\" o \"baja\"")
        acc = n.get("accion", "")
        if not isinstance(acc, str) or not acc.strip():
            errores.append(f"{donde} ({v}): falta el texto de «accion» entre comillas")
        if isinstance(v, (int, float)) and v in vistos:
            errores.append(f"{donde}: el valor {v} está repetido")
        if isinstance(v, (int, float)) and d:
            vistos.add(v)
            niveles.append({"nivel": float(v), "dir": d, "accion": str(acc).strip()})
    if not niveles and not errores:
        errores.append("No hay ningún nivel: falta al menos un bloque [[nivel]]")

    if errores:
        raise ConfigError("Errores en config.toml:\n• " + "\n• ".join(errores))

    ESTRATEGIAS = estr
    NIVELES = sorted(niveles, key=lambda x: -x["nivel"])
    HISTERESIS = hist / 100
    DEPEG_ALERTA = depeg / 100
    DEPEG_RESET = DEPEG_ALERTA / 2
    OBJETIVO_SEMANAL_USD = obj * 12 / 52
    return cfg


# ─────────────────────────────── utilidades ──────────────────────────────────

def _post_json(url, payload, timeout=20):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "alertas-pools/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _con_reintentos(fn, intentos=3):
    ultimo = None
    for i in range(intentos):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            ultimo = e
            time.sleep(1.5 * (i + 1))
    raise ultimo


def enc_addr(a):
    return a.lower().replace("0x", "").rjust(64, "0")


def enc_uint(n):
    return hex(int(n))[2:].rjust(64, "0")


def words(data_hex):
    d = data_hex[2:] if data_hex.startswith("0x") else data_hex
    return [d[i:i + 64] for i in range(0, len(d), 64)]


def w_uint(w):
    return int(w, 16)


def w_int(w):
    v = int(w, 16)
    return v - (1 << 256) if v >= (1 << 255) else v


def w_addr(w):
    return "0x" + w[-40:].lower()


class Chain:
    def __init__(self, rpc):
        self.rpc = rpc
        self._id = 0
        self._dec = {}

    def call(self, to, data, frm=None):
        self._id += 1
        tx = {"to": to, "data": data}
        if frm:
            tx["from"] = frm
        payload = {"jsonrpc": "2.0", "id": self._id, "method": "eth_call",
                   "params": [tx, "latest"]}
        res = _con_reintentos(lambda: _post_json(self.rpc, payload))
        if "error" in res:
            raise RuntimeError(f"eth_call error: {res['error']}")
        return res["result"]

    def decimals(self, token):
        t = token.lower()
        if t not in self._dec:
            self._dec[t] = w_uint(words(self.call(t, SEL["decimals"]))[0])
        return self._dec[t]

    def slot0(self, pool):
        w = words(self.call(pool, SEL["slot0"]))
        return w_uint(w[0]), w_int(w[1])          # sqrtPriceX96, tick

    def pool_tokens(self, pool):
        t0 = w_addr(words(self.call(pool, SEL["token0"]))[0])
        t1 = w_addr(words(self.call(pool, SEL["token1"]))[0])
        return t0, t1

    def factory(self, npm):
        return w_addr(words(self.call(npm, SEL["factory"]))[0])

    def get_pool(self, factory, a, b, fee):
        data = SEL["getPool"] + enc_addr(a) + enc_addr(b) + enc_uint(fee)
        return w_addr(words(self.call(factory, data))[0])

    def nft_ids(self, npm, owner):
        n = w_uint(words(self.call(npm, SEL["balanceOf"] + enc_addr(owner)))[0])
        ids = []
        for i in range(n):
            d = SEL["tokenOfOwnerByIndex"] + enc_addr(owner) + enc_uint(i)
            ids.append(w_uint(words(self.call(npm, d))[0]))
        return ids

    def position(self, npm, token_id):
        w = words(self.call(npm, SEL["positions"] + enc_uint(token_id)))
        return {
            "token0": w_addr(w[2]), "token1": w_addr(w[3]), "fee": w_uint(w[4]),
            "tickLower": w_int(w[5]), "tickUpper": w_int(w[6]),
            "liquidity": w_uint(w[7]),
        }

    def fees_pendientes(self, npm, token_id, owner):
        """Simula collect() desde la wallet dueña: devuelve comisiones reales."""
        d = (SEL["collect"] + enc_uint(token_id) + enc_addr(owner)
             + enc_uint(MAX_U128) + enc_uint(MAX_U128))
        w = words(self.call(npm, d, frm=owner))
        return w_uint(w[0]), w_uint(w[1])


# ─────────────────────────── matemáticas Uniswap V3 ──────────────────────────

def ratio_desde_raw(precio_raw_t1_por_t0, token0, dec0, dec1):
    """Convierte precio bruto (token1/token0) a UBTC por HYPE."""
    humano = precio_raw_t1_por_t0 * (10 ** (dec0 - dec1))
    return humano if token0.lower() == WHYPE.lower() else 1.0 / humano


def ratio_desde_sqrt(sqrt_x96, token0, dec0, dec1):
    return ratio_desde_raw((sqrt_x96 / Q96) ** 2, token0, dec0, dec1)


def ratio_desde_tick(tick, token0, dec0, dec1):
    return ratio_desde_raw(1.0001 ** tick, token0, dec0, dec1)


def cantidades(liq, sqrt_x96, tl, tu):
    """Cantidades brutas (amount0, amount1) de una posición."""
    sp = sqrt_x96 / Q96
    sa = 1.0001 ** (tl / 2)
    sb = 1.0001 ** (tu / 2)
    if sp <= sa:
        return liq * (sb - sa) / (sa * sb), 0.0
    if sp >= sb:
        return 0.0, liq * (sb - sa)
    return liq * (sb - sp) / (sp * sb), liq * (sp - sa)


# ────────────────────────────── formato español ──────────────────────────────

def num(x, dec=2):
    s = f"{x:,.{dec}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def ratio_fmt(r):
    return num(r, 6)


def ahora():
    return datetime.now(timezone.utc)


def dias_desde(iso):
    if not iso:
        return 0.0
    return (ahora() - datetime.fromisoformat(iso)).total_seconds() / 86400


# ───────────────────────────────── Telegram ──────────────────────────────────

def telegram(texto):
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("[aviso] Falta TELEGRAM_TOKEN o TELEGRAM_CHAT_ID; mensaje no enviado.")
        print(texto)
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for trozo in [texto[i:i + 3900] for i in range(0, len(texto), 3900)]:
        _con_reintentos(lambda: _post_json(url, {
            "chat_id": chat, "text": trozo, "parse_mode": "HTML",
            "disable_web_page_preview": True}))


# ─────────────────────────────── Hyperliquid ─────────────────────────────────

def precios_hyperliquid():
    """Devuelve dict con BTC, HYPE (perp) y UBTC (spot) en USD. Campos que
    no se puedan obtener quedan en None."""
    out = {"BTC": None, "HYPE": None, "UBTC": None}
    try:
        mids = _con_reintentos(lambda: _post_json(HL_API, {"type": "allMids"}))
        out["BTC"] = float(mids["BTC"]) if "BTC" in mids else None
        out["HYPE"] = float(mids["HYPE"]) if "HYPE" in mids else None
        meta = _con_reintentos(lambda: _post_json(HL_API, {"type": "spotMeta"}))
        idx_ubtc = next((t["index"] for t in meta["tokens"] if t["name"] == "UBTC"), None)
        idx_usdc = next((t["index"] for t in meta["tokens"] if t["name"] == "USDC"), 0)
        if idx_ubtc is not None:
            par = next((u for u in meta["universe"]
                        if u["tokens"] == [idx_ubtc, idx_usdc]), None)
            if par and par["name"] in mids:
                out["UBTC"] = float(mids[par["name"]])
    except Exception as e:  # noqa: BLE001
        print(f"[aviso] Hyperliquid API: {e}")
    return out


# ──────────────────────────────── lectura ────────────────────────────────────

def _leer_posiciones_dex(chain, dex, npm, wallet, pool_cache, factorias):
    """Lee las posiciones HYPE/UBTC abiertas de una wallet en un DEX.
    Lanza excepción si falla cualquier lectura (no devuelve listas a medias)."""
    lista = []
    for tid in chain.nft_ids(npm, wallet):
        p = chain.position(npm, tid)
        if p["liquidity"] == 0:
            continue                             # posición cerrada
        pair = {p["token0"], p["token1"]}
        if pair != {WHYPE.lower(), UBTC.lower()}:
            continue                             # solo nos interesa HYPE/UBTC
        if npm not in factorias:
            factorias[npm] = chain.factory(npm)
        key = (npm, p["token0"], p["token1"], p["fee"])
        if key not in pool_cache:
            pool = chain.get_pool(factorias[npm], p["token0"], p["token1"], p["fee"])
            sq, tk = chain.slot0(pool)
            pool_cache[key] = (pool, sq, tk)
        pool, sq, tk = pool_cache[key]
        dd0, dd1 = chain.decimals(p["token0"]), chain.decimals(p["token1"])
        a0, a1 = cantidades(p["liquidity"], sq, p["tickLower"], p["tickUpper"])
        f0, f1 = chain.fees_pendientes(npm, tid, wallet)
        a0, a1 = a0 / 10 ** dd0, a1 / 10 ** dd1
        f0, f1 = f0 / 10 ** dd0, f1 / 10 ** dd1
        hype_es_t0 = p["token0"] == WHYPE.lower()
        if hype_es_t0:
            hype, ubtc, fh, fu = a0, a1, f0, f1
        else:
            hype, ubtc, fh, fu = a1, a0, f1, f0
        r_pool = ratio_desde_sqrt(sq, p["token0"], dd0, dd1)
        ra = ratio_desde_tick(p["tickLower"], p["token0"], dd0, dd1)
        rb = ratio_desde_tick(p["tickUpper"], p["token0"], dd0, dd1)
        lo, hi = min(ra, rb), max(ra, rb)
        # El lado se decide con los ticks (exacto), no comparando decimales.
        # Si HYPE es token0, tick alto = ratio alto; si no, al revés.
        en_rango = p["tickLower"] <= tk < p["tickUpper"]
        if en_rango:
            lado = "dentro"
        else:
            tick_arriba = tk >= p["tickUpper"]
            lado = "arriba" if tick_arriba == hype_es_t0 else "abajo"
        valor_ubtc = ubtc + hype * r_pool
        fees_ubtc = fu + fh * r_pool
        lista.append({
            "id": f"{dex}#{tid}", "dex": dex, "fee": p["fee"],
            "rango": (lo, hi), "en_rango": en_rango, "lado": lado,
            "ratio_pool": r_pool,
            "hype": hype, "ubtc": ubtc, "valor_ubtc": valor_ubtc,
            "fees_hype": fh, "fees_ubtc": fu, "fees_total_ubtc": fees_ubtc,
        })
    return lista


def leer_todo(chain):
    """Lee ratio, precios y posiciones. Devuelve un dict 'snapshot'."""
    t0, t1 = chain.pool_tokens(POOL_REFERENCIA)
    d0, d1 = chain.decimals(t0), chain.decimals(t1)
    sqrt_ref, _ = chain.slot0(POOL_REFERENCIA)
    ratio = ratio_desde_sqrt(sqrt_ref, t0, d0, d1)

    precios = precios_hyperliquid()
    btc_usd = precios["BTC"] or precios["UBTC"]

    pool_cache = {}          # (npm, t0, t1, fee) -> (pool, sqrt, tick)
    factorias = {}
    estrategias = {}

    for nombre, (env, _) in ESTRATEGIAS.items():
        wallet = os.environ.get(env, "").strip()
        lista = []
        incompleta = []                          # DEX que no se han podido leer
        if not wallet:
            estrategias[nombre] = {"wallet": None, "posiciones": [], "incompleta": []}
            continue
        for dex, npm in POSITION_MANAGERS.items():
            # Si falla CUALQUIER lectura de este DEX, se descarta el DEX entero
            # y se marca como incompleto: así no se borra su estado (días fuera
            # de rango) por un fallo pasajero del RPC.
            try:
                lista += _leer_posiciones_dex(chain, dex, npm, wallet,
                                              pool_cache, factorias)
            except Exception as e:  # noqa: BLE001
                print(f"[aviso] {nombre} · {dex}: lectura fallida ({type(e).__name__})")
                incompleta.append(dex)
        estrategias[nombre] = {"wallet": wallet, "posiciones": lista,
                               "incompleta": incompleta}

    return {"ratio": ratio, "precios": precios, "btc_usd": btc_usd,
            "estrategias": estrategias, "pool_ref_tokens": (t0, t1)}


# ─────────────────────────────── estado ──────────────────────────────────────

def cargar_estado(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def guardar_estado(path, st):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


# ─────────────────────────────── alertas ─────────────────────────────────────

def usd(x_ubtc, btc_usd):
    return f" (≈{num(x_ubtc * btc_usd, 0)} $)" if btc_usd else ""


def evaluar_niveles(ratio, st):
    """Devuelve mensajes de niveles cruzados. Estado por nivel: 'arriba'/'abajo'."""
    msgs = []
    zonas = st.setdefault("niveles", {})
    actuales = {f"{n['nivel']:.6f}" for n in NIVELES}
    for k in list(zonas):
        if k not in actuales:
            del zonas[k]                         # nivel borrado de config.toml
    for n in NIVELES:
        k = f"{n['nivel']:.6f}"
        lvl = n["nivel"]
        previo = zonas.get(k)
        if ratio > lvl * (1 + HISTERESIS):
            ahora_z = "arriba"
        elif ratio < lvl * (1 - HISTERESIS):
            ahora_z = "abajo"
        else:
            ahora_z = previo                     # dentro de la banda: no cambia
        if previo is None:
            zonas[k] = ahora_z or ("arriba" if ratio >= lvl else "abajo")
            continue                             # primera ejecución: no avisar
        if ahora_z and ahora_z != previo:
            zonas[k] = ahora_z
            if (n["dir"] == "up" and ahora_z == "arriba") or \
               (n["dir"] == "down" and ahora_z == "abajo"):
                flecha = "⬆️" if ahora_z == "arriba" else "⬇️"
                msgs.append(
                    f"{flecha} <b>Ratio cruza {ratio_fmt(lvl)}</b>\n"
                    f"Ratio actual: {ratio_fmt(ratio)}\n"
                    f"👉 {html.escape(n['accion'])}")
            else:
                msgs.append(f"↩️ Ratio vuelve a cruzar {ratio_fmt(lvl)} "
                            f"(ahora {ratio_fmt(ratio)}). Sin acción necesaria.")
    return msgs


def evaluar_paridad(precios, st):
    btc, ubtc = precios.get("BTC"), precios.get("UBTC")
    if not btc or not ubtc:
        return []
    desv = ubtc / btc - 1
    activo = st.get("depeg_activo", False)
    if not activo and abs(desv) > DEPEG_ALERTA:
        st["depeg_activo"] = True
        return [f"🚨 <b>UBTC se separa de BTC: {num(desv * 100, 2)} %</b>\n"
                f"UBTC {num(ubtc, 0)} $ · BTC {num(btc, 0)} $\n"
                f"👉 Regla de emergencia: retira la liquidez y espera a que se aclare."]
    if activo and abs(desv) < DEPEG_RESET:
        st["depeg_activo"] = False
        return [f"✅ UBTC vuelve a la paridad con BTC ({num(desv * 100, 2)} %)."]
    return []


def texto_lado(lado):
    return {"dentro": "en rango ✅",
            "arriba": "fuera por arriba ⬆️ (100 % UBTC)",
            "abajo": "fuera por abajo ⬇️ (100 % HYPE)"}[lado]


def lado_confirmado(p, previo):
    """Lado «oficial» de una posición para los avisos, con el mismo margen
    anti-repetición que los niveles. Si el ratio está a menos de
    HISTERESIS de un borde del rango, se mantiene el lado anterior: así un
    ratio que oscila sobre el borde no manda un aviso cada 10 minutos."""
    if previo is None:
        return p["lado"]
    lo, hi = p["rango"]
    r = p["ratio_pool"]
    if p["lado"] == "arriba" and r > hi * (1 + HISTERESIS):
        return "arriba"
    if p["lado"] == "abajo" and r < lo * (1 - HISTERESIS):
        return "abajo"
    if p["lado"] == "dentro" and lo * (1 + HISTERESIS) <= r <= hi * (1 - HISTERESIS):
        return "dentro"
    if p["lado"] != "dentro" and previo != "dentro" and previo != p["lado"]:
        return p["lado"]                         # saltó el rango entero de golpe
    return previo                                # dentro de la banda: no cambia


def evaluar_posiciones(snap, st):
    msgs = []
    pos_st = st.setdefault("posiciones", {})
    vistos = set()
    protegidas = set()                           # (estrategia, dex) no leídos esta vez
    btc = snap["btc_usd"]
    for nombre, info in snap["estrategias"].items():
        dias_aviso = ESTRATEGIAS[nombre][1]
        for dex in info.get("incompleta", []):
            protegidas.add((nombre, dex))
        for p in info["posiciones"]:
            key = f"{nombre}|{p['id']}"
            vistos.add(key)
            prev = pos_st.get(key)
            if prev is None:
                pos_st[key] = {"lado": p["lado"],
                               "fuera_desde": None if p["en_rango"] else ahora().isoformat(),
                               "aviso_recolocar": False}
                continue

            # El contador de días empieza en la salida REAL del rango, aunque
            # el aviso espere a que el ratio supere el margen.
            if not p["en_rango"] and not prev.get("fuera_desde"):
                prev["fuera_desde"] = ahora().isoformat()

            lado = lado_confirmado(p, prev["lado"])
            if lado != prev["lado"]:
                rng = f"{ratio_fmt(p['rango'][0])} – {ratio_fmt(p['rango'][1])}"
                extra = ""
                if nombre == "Acumulación" and lado == "dentro":
                    extra = "\n👉 Normal: está comprando HYPE barato. No hagas nada."
                elif nombre == "Acumulación" and lado == "arriba":
                    extra = "\n👉 Ciclo cerrado: ha vuelto a vender el HYPE por UBTC."
                elif lado != "dentro":
                    extra = (f"\n👉 Regla: si sigue fuera más de {dias_aviso} días, recoloca."
                             if dias_aviso else "")
                msgs.append(
                    f"📍 <b>{nombre}</b> ({p['dex']}): {texto_lado(lado)}\n"
                    f"Rango {rng} · ratio {ratio_fmt(p['ratio_pool'])}{extra}")
                if lado == "dentro":
                    prev["fuera_desde"] = None
                elif prev["lado"] != "dentro":           # cruzó el rango entero
                    prev["fuera_desde"] = ahora().isoformat()
                prev["lado"] = lado
                prev["aviso_recolocar"] = False
            elif lado == "dentro" and p["en_rango"] and prev.get("fuera_desde"):
                prev["fuera_desde"] = None           # rozó el borde y volvió: no cuenta

            # aviso de recolocar tras X días fuera (no aplica a Acumulación)
            if (lado != "dentro" and not p["en_rango"] and dias_aviso
                    and not prev.get("aviso_recolocar")
                    and dias_desde(prev.get("fuera_desde")) >= dias_aviso):
                prev["aviso_recolocar"] = True
                msgs.append(
                    f"⏰ <b>{nombre}</b> lleva más de {dias_aviso} días fuera de rango "
                    f"({texto_lado(lado)}).\n"
                    f"👉 Toca recolocarlo con los mismos % sobre el ratio actual "
                    f"({ratio_fmt(snap['ratio'])}). Cobra antes las comisiones "
                    f"({num(p['fees_total_ubtc'], 6)} UBTC{usd(p['fees_total_ubtc'], btc)}).")
    for key in list(pos_st):
        if key in vistos:
            continue
        nombre, _, pid = key.partition("|")
        if (nombre, pid.split("#")[0]) in protegidas:
            continue                              # no se pudo leer: conservar su estado
        del pos_st[key]                           # posición cerrada: olvidarla
    return msgs


def resumen(snap, st):
    btc = snap["btc_usd"]
    pr = snap["precios"]
    r = snap["ratio"]
    hoy = datetime.now(ZONA).strftime("%d/%m/%Y %H:%M")
    lineas = [f"📊 <b>Resumen diario</b> · {hoy}", ""]
    previo = st.get("ratio_resumen_anterior")
    var = f" ({'+' if r >= previo else ''}{num((r / previo - 1) * 100, 2)} % vs ayer)" if previo else ""
    lineas.append(f"Ratio HYPE/UBTC: <b>{ratio_fmt(r)}</b>{var}")
    if pr.get("HYPE") and pr.get("BTC"):
        lineas.append(f"HYPE {num(pr['HYPE'], 2)} $ · BTC {num(pr['BTC'], 0)} $")
    if pr.get("UBTC") and pr.get("BTC"):
        lineas.append(f"Paridad UBTC/BTC: {num((pr['UBTC'] / pr['BTC'] - 1) * 100, 2)} %")
    total_v = total_f = 0.0
    for nombre, info in snap["estrategias"].items():
        lineas.append("")
        if not info["wallet"]:
            lineas.append(f"<b>{nombre}</b>: wallet sin configurar")
            continue
        for dex in info.get("incompleta", []):
            lineas.append(f"⚠️ <b>{nombre}</b>: no he podido leer {dex} en esta ejecución")
        if not info["posiciones"]:
            if not info.get("incompleta"):
                lineas.append(f"<b>{nombre}</b>: sin posiciones HYPE/UBTC abiertas")
            continue
        for p in info["posiciones"]:
            key = f"{nombre}|{p['id']}"
            fuera = (st.get("posiciones", {}).get(key) or {}).get("fuera_desde")
            dias = f" · {num(dias_desde(fuera), 1)} días" if fuera else ""
            lineas.append(f"<b>{nombre}</b> ({p['dex']} {num(p['fee'] / 10000, 2)} %)")
            lineas.append(f"  Rango {ratio_fmt(p['rango'][0])} – {ratio_fmt(p['rango'][1])}")
            lineas.append(f"  Estado: {texto_lado(p['lado'])}{dias}")
            lineas.append(f"  Valor: {num(p['valor_ubtc'], 5)} UBTC{usd(p['valor_ubtc'], btc)}"
                          f" · {num(p['hype'], 2)} HYPE + {num(p['ubtc'], 5)} UBTC")
            lineas.append(f"  Comisiones: {num(p['fees_hype'], 4)} HYPE + "
                          f"{num(p['fees_ubtc'], 6)} UBTC = <b>{num(p['fees_total_ubtc'], 6)} UBTC</b>"
                          f"{usd(p['fees_total_ubtc'], btc)}")
            total_v += p["valor_ubtc"]
            total_f += p["fees_total_ubtc"]
    lineas += ["", f"💼 Total: {num(total_v, 5)} UBTC{usd(total_v, btc)}",
               f"💰 Comisiones pendientes: {num(total_f, 6)} UBTC{usd(total_f, btc)}"]
    if datetime.now(ZONA).weekday() == 6 and btc:      # domingo: día de cosecha
        sem = total_f * btc
        retirar = min(sem, OBJETIVO_SEMANAL_USD)
        lineas += ["", "🗓️ <b>Domingo de cosecha</b>",
                   f"Comisiones pendientes: ≈{num(sem, 0)} $ (objetivo semanal {num(OBJETIVO_SEMANAL_USD, 0)} $)",
                   f"👉 Haz la foto en la Excel, cobra y retira hasta {num(retirar, 0)} $; "
                   f"reinvierte el resto ({num(max(sem - retirar, 0), 0)} $)."]
    st["ratio_resumen_anterior"] = r
    return "\n".join(lineas)


def autocomprobacion(chain):
    """Verifica que los gestores de posiciones apuntan a pools WHYPE/UBTC reales."""
    out = []
    for dex, npm in POSITION_MANAGERS.items():
        try:
            fac = chain.factory(npm)
            pool = chain.get_pool(fac, WHYPE, UBTC, 3000)
            ok = pool != "0x" + "0" * 40
            out.append(f"{'✅' if ok else '⚠️'} {dex}: pool WHYPE/UBTC 0,3 % "
                       f"{pool[:8]}…{pool[-4:] if ok else ' no encontrado'}")
        except Exception as e:  # noqa: BLE001
            out.append(f"⚠️ {dex}: gestor de posiciones no válido ({type(e).__name__})")
    return out


# ──────────────────────────────── main ───────────────────────────────────────

def main():
    modo = os.environ.get("MODO", "check").strip().lower()
    if modo not in ("check", "resumen", "test"):
        print(f"[aviso] modo desconocido «{modo}»: uso check")
        modo = "check"
    path = os.environ.get("STATE_FILE", "estado.json")
    st = cargar_estado(path)

    try:
        cargar_config(os.environ.get("CONFIG_FILE")
                      or os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.toml"))
    except ConfigError as e:
        texto = str(e)
        print("[error] config.toml no válido")
        if modo == "test" or st.get("error_config") != texto:
            telegram("⚠️ <b>No puedo usar config.toml</b>\n" + html.escape(texto)
                     + "\n\nCorrígelo en GitHub. Mientras tanto no vigilo nada.")
        st["error_config"] = texto
        guardar_estado(path, st)
        # Salida «correcta» salvo en modo test: el aviso ya va por Telegram
        # (una sola vez) y así GitHub no manda un correo de fallo cada 10 min.
        sys.exit(1 if modo == "test" else 0)
    if st.pop("error_config", None):
        telegram("✅ config.toml corregido. Vuelvo a vigilar con los niveles nuevos.")

    chain = Chain(RPC_URL)

    try:
        snap = leer_todo(chain)
    except Exception as e:  # noqa: BLE001
        st["fallos"] = st.get("fallos", 0) + 1
        print(f"[error] lectura fallida ({st['fallos']} seguidas): {type(e).__name__}")
        if st["fallos"] == FALLOS_PARA_AVISAR or modo == "test":
            telegram(f"⚠️ No puedo leer datos de HyperEVM desde hace "
                     f"{st['fallos']} ejecuciones. Revisa la pestaña Actions de GitHub.")
        guardar_estado(path, st)
        sys.exit(0 if modo != "test" else 1)

    if st.get("fallos", 0) >= FALLOS_PARA_AVISAR:
        telegram("✅ Vuelvo a leer datos correctamente.")
    st["fallos"] = 0

    # Lecturas parciales: un DEX de alguna wallet no se ha podido leer.
    # Se conserva su estado y se avisa si dura ~1 hora.
    parciales = sorted({f"{n} · {d}" for n, i in snap["estrategias"].items()
                        for d in i.get("incompleta", [])})
    if parciales:
        st["fallos_parciales"] = st.get("fallos_parciales", 0) + 1
        if st["fallos_parciales"] == FALLOS_PARA_AVISAR:
            telegram("⚠️ Desde hace ~1 hora no puedo leer: " + ", ".join(parciales)
                     + ". Sigo vigilando el resto; las alertas de esas posiciones "
                       "quedan en pausa hasta que vuelva a leerlas.")
    else:
        if st.get("fallos_parciales", 0) >= FALLOS_PARA_AVISAR:
            telegram("✅ Vuelvo a leer todas las posiciones correctamente.")
        st["fallos_parciales"] = 0

    msgs = []
    msgs += evaluar_paridad(snap["precios"], st)
    msgs += evaluar_niveles(snap["ratio"], st)
    msgs += evaluar_posiciones(snap, st)

    if modo == "test":
        cab = ["🤖 <b>Prueba del bot de alertas</b>",
               f"Ratio HYPE/UBTC ahora: {ratio_fmt(snap['ratio'])}"]
        cab += autocomprobacion(chain)
        cab.append("")
        cab.append("📋 <b>Niveles leídos de config.toml</b>")
        for n in NIVELES:
            flecha = "⬆️" if n["dir"] == "up" else "⬇️"
            cab.append(f"{flecha} {ratio_fmt(n['nivel'])}")
        dias = ", ".join(f"{k} {v} d" if v else f"{k} sin aviso" for k, (_, v) in ESTRATEGIAS.items())
        cab.append(f"Recolocar tras: {dias}")
        cab.append(f"Objetivo semanal: {num(OBJETIVO_SEMANAL_USD, 0)} $")
        telegram("\n".join(cab))
        telegram(resumen(snap, st))
    elif modo == "resumen":
        telegram(resumen(snap, st))

    for m in msgs:
        telegram(m)

    st["ultima_ejecucion"] = ahora().isoformat()
    guardar_estado(path, st)
    # Log mínimo (el repositorio puede ser público: no imprimimos detalles)
    print(f"OK · modo={modo} · alertas={len(msgs)}")


if __name__ == "__main__":
    main()
