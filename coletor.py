#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Coletor de promoções de jogos.

Fontes:
  - CheapShark (API JSON, preços em USD convertidos para BRL via AwesomeAPI)
  - Nuuvem     (scraping best-effort; pode bloquear robôs)
  - Hype Games (scraping dos <product-card-component data-product="...">)

Saída: ofertas.json (na mesma pasta deste script) com:
  { "updatedAt": "<ISO 8601 UTC>", "items": [ {id, title, store, normalPriceBrl,
    salePriceBrl, savings, url, thumb}, ... ] }

Uso:
  python coletor.py --once   # coleta uma vez e sai
  python coletor.py          # coleta a cada 3600 segundos (Ctrl+C para parar)

Dependências: requests, beautifulsoup4
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

# --------------------------------------------------------------------------- #
# Configuração
# --------------------------------------------------------------------------- #

CHEAPSHARK_DEALS_URL = (
    "https://www.cheapshark.com/api/1.0/deals"
    "?pageSize=40&onSale=1&sortBy=Savings&desc=1"
)
CHEAPSHARK_STORES_URL = "https://www.cheapshark.com/api/1.0/stores"
CHEAPSHARK_REDIRECT_URL = "https://www.cheapshark.com/redirect?dealID="
AWESOMEAPI_URL = "https://economia.awesomeapi.com.br/json/last/USD-BRL"
NUUVEM_URL = (
    "https://www.nuuvem.com/br-pt/catalog/price/promo/sort/bestselling/sort-mode/desc"
)
NUUVEM_BASE = "https://www.nuuvem.com"
HYPE_URL = "https://hype.games/br/promocoes"
HYPE_BASE = "https://hype.games"

FALLBACK_USD_BRL = 5.80
REQUEST_TIMEOUT = 20  # segundos
LOOP_INTERVAL = 3600  # segundos
OUTPUT_FILE = Path(__file__).resolve().parent / "ofertas.json"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}

PRICE_RE = re.compile(r"R\$\s*([\d\.]+,\d{2}|\d+(?:,\d{2})?)")


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #

def info(msg: str) -> None:
    print(f"[INFO] {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"[AVISO] {msg}", flush=True)


def to_float(value: Any, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_brl(text: str) -> float | None:
    """Converte '1.299,90' ou '49,90' em float."""
    try:
        return float(text.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def absolute_url(url: str | None, base: str) -> str:
    """Normaliza URLs relativas e protocol-relative ('//host/...')."""
    if not url:
        return ""
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base, url)


def build_item(
    item_id: str,
    title: str,
    store: str,
    normal_brl: float,
    sale_brl: float,
    savings: float,
    url: str,
    thumb: str,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "title": title,
        "store": store,
        "normalPriceBrl": round(normal_brl, 2),
        "salePriceBrl": round(sale_brl, 2),
        "savings": round(savings, 2),  # percentual de 0 a 100
        "url": url,
        "thumb": thumb,
    }


def calc_savings(normal: float, sale: float) -> float:
    if normal <= 0:
        return 0.0
    return max(0.0, (1 - sale / normal) * 100)


# --------------------------------------------------------------------------- #
# Câmbio
# --------------------------------------------------------------------------- #

def get_usd_brl() -> float:
    """Cotação USD->BRL (campo 'bid'); usa FALLBACK_USD_BRL se algo falhar."""
    try:
        resp = requests.get(
            AWESOMEAPI_URL, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT
        )
        resp.raise_for_status()
        rate = to_float(resp.json()["USDBRL"]["bid"])
        if rate is None or rate <= 0:
            raise ValueError(f"cotação inválida: {rate!r}")
        info(f"Cotação USD->BRL: {rate:.4f}")
        return rate
    except Exception as exc:  # noqa: BLE001 - qualquer falha cai no fallback
        warn(f"Falha ao obter cotação ({exc}). Usando fallback {FALLBACK_USD_BRL:.2f}.")
        return FALLBACK_USD_BRL


# --------------------------------------------------------------------------- #
# CheapShark
# --------------------------------------------------------------------------- #

def get_cheapshark_stores() -> dict[str, str]:
    """Mapa storeID -> nome da loja. Falha aqui não impede a coleta."""
    try:
        resp = requests.get(
            CHEAPSHARK_STORES_URL, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT
        )
        resp.raise_for_status()
        return {str(s["storeID"]): str(s["storeName"]) for s in resp.json()}
    except Exception as exc:  # noqa: BLE001
        warn(f"CheapShark: não foi possível obter nomes das lojas ({exc}).")
        return {}


def collect_cheapshark(usd_brl: float) -> list[dict[str, Any]]:
    # A API recusa (HTTP 400) o User-Agent genérico do requests.
    resp = requests.get(
        CHEAPSHARK_DEALS_URL, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT
    )
    resp.raise_for_status()
    deals = resp.json()
    if not isinstance(deals, list):
        raise ValueError("resposta inesperada da API (não é uma lista)")

    stores = get_cheapshark_stores()
    items: list[dict[str, Any]] = []
    for d in deals:
        try:
            sale_usd = to_float(d.get("salePrice"))
            normal_usd = to_float(d.get("normalPrice"))
            deal_id = d.get("dealID")
            title = (d.get("title") or "").strip()
            if sale_usd is None or normal_usd is None or not deal_id or not title:
                continue
            savings = to_float(d.get("savings"), None)
            if savings is None:
                savings = calc_savings(normal_usd, sale_usd)
            store_id = str(d.get("storeID", ""))
            items.append(
                build_item(
                    item_id=f"cheapshark-{deal_id}",
                    title=title,
                    store=stores.get(store_id) or f"CheapShark #{store_id}",
                    normal_brl=normal_usd * usd_brl,
                    sale_brl=sale_usd * usd_brl,
                    savings=savings,
                    url=CHEAPSHARK_REDIRECT_URL + quote(str(deal_id), safe="%"),
                    thumb=d.get("thumb") or "",
                )
            )
        except Exception as exc:  # noqa: BLE001 - ignora só o item problemático
            warn(f"CheapShark: item ignorado ({exc}).")
    return items


# --------------------------------------------------------------------------- #
# Hype Games
# --------------------------------------------------------------------------- #

def collect_hype() -> list[dict[str, Any]]:
    resp = requests.get(HYPE_URL, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
    if resp.status_code in (401, 403, 429, 503):
        warn(f"Hype Games: acesso bloqueado (HTTP {resp.status_code}). Ignorando.")
        return []
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    cards = soup.find_all("product-card-component")
    if not cards:
        warn("Hype Games: nenhum card encontrado (o HTML pode ter mudado).")
        return []

    items: list[dict[str, Any]] = []
    for card in cards:
        try:
            raw = card.get("data-product")
            if not raw:
                continue
            p = json.loads(raw)
            if p.get("isAvailable") is False:
                continue
            if (p.get("priceCurrency") or "BRL") != "BRL":
                continue

            sale = to_float(p.get("currentPrice"))
            normal = to_float(p.get("originalPrice"))
            title = (p.get("name") or "").strip()
            # 'discount' e 'hasPromotion' vêm inconsistentes; calculamos nós mesmos.
            if not title or sale is None or normal is None or sale < 0 or normal <= sale:
                continue

            items.append(
                build_item(
                    item_id=f"hype-{p.get('id')}",
                    title=title,
                    store="Hype Games",
                    normal_brl=normal,
                    sale_brl=sale,
                    savings=calc_savings(normal, sale),
                    url=absolute_url(p.get("link"), HYPE_BASE),
                    thumb=absolute_url(p.get("image"), HYPE_BASE),
                )
            )
        except Exception as exc:  # noqa: BLE001
            warn(f"Hype Games: card ignorado ({exc}).")

    if not items:
        warn("Hype Games: cards encontrados, mas nenhum com desconto válido.")
    return items



# --------------------------------------------------------------------------- #
# Nuuvem (best-effort: o site costuma usar proteção anti-bot)
# --------------------------------------------------------------------------- #

def _nuuvem_find_container(anchor):
    """Sobe a partir do <a> até achar um bloco com pelo menos 2 preços em R$."""
    node = anchor
    for _ in range(5):
        if node is None:
            break
        if len(PRICE_RE.findall(node.get_text(" ", strip=True))) >= 2:
            return node
        node = node.parent
    return None


def _nuuvem_title(anchor, container, img) -> str:
    title = (anchor.get("title") or "").strip() or (anchor.get("aria-label") or "").strip()
    if not title and img is not None and img.get("alt"):
        title = img.get("alt").strip()
    if not title:
        heading = container.find(
            lambda t: t.name in ("h1", "h2", "h3", "h4", "h5", "h6")
            or any(k in " ".join(t.get("class", [])).lower() for k in ("title", "name"))
        )
        title = heading.get_text(" ", strip=True) if heading else ""
    return title


def collect_nuuvem() -> list[dict[str, Any]]:
    resp = requests.get(NUUVEM_URL, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
    if resp.status_code in (401, 403, 429, 503):
        warn(
            f"Nuuvem: acesso bloqueado (HTTP {resp.status_code}), "
            "provavelmente proteção anti-bot. Ignorando."
        )
        return []
    resp.raise_for_status()

    if "Client Challenge" in resp.text[:5000]:
        warn("Nuuvem: página de desafio anti-bot recebida. Ignorando.")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    anchors = soup.select('a[href*="/item/"]')
    if not anchors:
        warn("Nuuvem: nenhum link de produto encontrado (o HTML pode ter mudado).")
        return []

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for a in anchors:
        try:
            url = absolute_url(a.get("href"), NUUVEM_BASE).split("?")[0]
            if not url or url in seen:
                continue

            container = _nuuvem_find_container(a)
            if container is None:
                continue
            # Evita blocos que agrupam vários produtos diferentes.
            links = {
                (x.get("href") or "").split("?")[0]
                for x in container.select('a[href*="/item/"]')
            }
            if len(links) > 1:
                continue

            text = container.get_text(" ", strip=True)
            prices = [v for v in (parse_brl(m) for m in PRICE_RE.findall(text)) if v is not None]
            if len(prices) < 2:
                continue
            normal, sale = max(prices), min(prices)
            if normal <= sale:
                continue

            img = container.find("img")
            title = _nuuvem_title(a, container, img)
            if not title:
                continue

            thumb = ""
            if img is not None:
                thumb = img.get("src") or ""
                if not thumb or thumb.startswith("data:"):
                    thumb = img.get("data-src") or ""

            seen.add(url)
            items.append(
                build_item(
                    item_id="nuuvem-" + url.rstrip("/").rsplit("/", 1)[-1],
                    title=title,
                    store="Nuuvem",
                    normal_brl=normal,
                    sale_brl=sale,
                    savings=calc_savings(normal, sale),
                    url=url,
                    thumb=absolute_url(thumb, NUUVEM_BASE),
                )
            )
        except Exception as exc:  # noqa: BLE001
            warn(f"Nuuvem: item ignorado ({exc}).")

    if not items:
        warn("Nuuvem: HTML recebido, mas não foi possível extrair ofertas (layout mudou?).")
    return items



# --------------------------------------------------------------------------- #
# Orquestração
# --------------------------------------------------------------------------- #

def safe_collect(name: str, func, *args) -> list[dict[str, Any]]:
    """Executa um coletor isolado: qualquer erro vira aviso e lista vazia."""
    try:
        items = func(*args)
        info(f"{name}: {len(items)} oferta(s) coletada(s).")
        return items
    except Exception as exc:  # noqa: BLE001
        warn(f"{name}: falha na coleta ({type(exc).__name__}: {exc}). Continuando.")
        return []


def existing_item_count(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return len(json.load(fh).get("items", []))
    except Exception:  # noqa: BLE001
        return 0


def save_output(items: list[dict[str, Any]]) -> str | None:
    """Grava o ofertas.json e devolve o JSON gravado (None se manteve o anterior)."""
    if not items and existing_item_count(OUTPUT_FILE) > 0:
        warn("Nenhuma oferta coletada; mantendo o ofertas.json anterior.")
        return

    payload = {
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "items": items,
    }
    json_str = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp = OUTPUT_FILE.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json_str)
    os.replace(tmp, OUTPUT_FILE)  # escrita atômica
    info(f"{len(items)} oferta(s) salva(s) em {OUTPUT_FILE}")
    return json_str


def publish_gist(json_str: str) -> None:
    """Publica o ofertas.json no GitHub Gist. Nunca levanta exceção."""
    try:
        token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        gist_id = (os.environ.get("GIST_ID") or "").strip()
        if not token or not gist_id:
            info("Gist: GITHUB_TOKEN e/ou GIST_ID não definidos; publicação ignorada.")
            return

        resp = requests.patch(
            f"https://api.github.com/gists/{gist_id}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"files": {"ofertas.json": {"content": json_str}}},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            warn(
                f"Gist: falha ao publicar (HTTP {resp.status_code}): "
                f"{resp.text[:200]!r}. O ofertas.json local foi mantido."
            )
            return
        info("Gist atualizado com sucesso.")
    except Exception as exc:  # noqa: BLE001 - o Gist nunca derruba o coletor
        warn(f"Gist: falha ao publicar ({type(exc).__name__}: {exc}). Continuando.")


def run_once() -> None:
    info("Iniciando coleta...")
    usd_brl = get_usd_brl()

    items: list[dict[str, Any]] = []
    items += safe_collect("CheapShark", collect_cheapshark, usd_brl)
    items += safe_collect("Nuuvem", collect_nuuvem)
    items += safe_collect("Hype Games", collect_hype)

    json_str = save_output(items)
    if len(items) > 0 and json_str is not None:
        publish_gist(json_str)


def main() -> int:
    parser = argparse.ArgumentParser(description="Coletor de promoções de jogos.")
    parser.add_argument(
        "--once",
        action="store_true",
        help="executa uma única coleta e sai (sem isso, repete a cada 3600 s)",
    )
    args = parser.parse_args()

    if args.once:
        run_once()
        return 0

    info(f"Modo contínuo: nova coleta a cada {LOOP_INTERVAL} segundos (Ctrl+C para sair).")
    try:
        while True:
            try:
                run_once()
            except Exception as exc:  # noqa: BLE001 - o loop nunca deve morrer
                warn(f"Erro inesperado no ciclo ({type(exc).__name__}: {exc}).")
            info(f"Aguardando {LOOP_INTERVAL} segundos até a próxima coleta...")
            time.sleep(LOOP_INTERVAL)
    except KeyboardInterrupt:
        info("Encerrado pelo usuário.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

