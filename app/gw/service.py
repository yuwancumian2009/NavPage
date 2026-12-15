"""网关编排：把反代、证书、DDNS、FRP 四件事串起来，并和卡片数据保持一致。

一条核心原则：**卡片就是规则**。
  * 卡片的 `proxy_domain` 是反代域名，`url_lan` 是后端地址，改卡片 → 路由立刻变；
  * 卡片没有 proxy_domain 时，按 `<容器名>.<根域名>` 自动推；
  * FRP 的 proxy 列表也由卡片推，所以不会出现「卡片删了隧道还在」的幽灵规则。

证书签发走 DNS-01 + 通配符：一张 `*.example.com` 覆盖所有卡片，加新卡片不用重新签，
也不会因为签发频率撞 Let's Encrypt 的每周限额（同一域名 5 张/周）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import struct
import threading
import time
from urllib.parse import urlsplit

from . import acme as acme_mod
from . import ddns as ddns_mod
from . import waf as waf_mod
from . import dnsprov, frpc
from .certs import CertStore, safe_name
from .proxy import ProxyEngine


# 端口连不上多久才真正摘掉隧道（秒）。容器重建/重启时端口会短暂关闭，
# 立刻摘掉会让 frpc 配置来回抖动（45 秒自愈循环里每轮都判「变了」→ 反复重启）。
# 宽限期内保留隧道：frps 侧返回 502（后端挂了），域名本身还在，用户知道该等服务起来。
FRP_DEAD_GRACE = 90


def _target_listening(host: str, port: int, timeout: float = 0.6) -> bool:
    """目标端口是否有人监听。

    只把明确的「连接被拒 / 主机不可达 / 域名解析失败」判为死掉；
    超时、权限之类一律当活着的，宁可多一条隧道也不要误删好用的。
    """
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except socket.timeout:
        return True
    except OSError as e:
        import errno
        if getattr(e, "errno", None) in (errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH):
            return False
        return not isinstance(e, socket.gaierror)


def default_gateway_ip() -> str:
    """容器默认网关 = 宿主机在 docker bridge 上的地址。

    从容器里访问「宿主机发布的端口」，走网关 IP 最稳（172.17.0.1:8096 这种），
    不需要知道 NAS 的 LAN IP，也不受 navpage 自己跑在哪个网络影响。
    """
    try:
        with open("/proc/net/route", encoding="utf-8") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) < 3:
                    continue
                if parts[1] == "00000000":      # destination 0.0.0.0
                    gw = int(parts[2], 16)
                    return socket.inet_ntoa(struct.pack("<L", gw))
    except Exception:
        pass
    return ""


def slugify(text: str, fallback: str = "") -> str:
    s = (text or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:40] or fallback


def sub_label(base: str, prefix: str) -> str:
    """给自动生成的子域标签套实例前缀：prefix='nas' + base='emby' -> 'nas-emby'。

    两台 NavPage 共用同一个域名后缀（一台本机反代、另一台 FRP 指过来）时，
    同名容器会抢同一个域名；给一边加前缀即可分开。已经带前缀的不重复加。
    """
    b = slugify(base)
    p = slugify(prefix or "")
    if not b:
        return b
    if p and not b.startswith(p + "-"):
        return f"{p}-{b}"
    return b


def _is_auto_domain(cur_host: str, new_domain: str, prefix: str) -> bool:
    """cur_host 是不是「子域前缀变化之前自动生成的那个域名」。

    打开前缀：旧自动地址 emby.o.hhxin.top 要迁到 vps-emby.o.hhxin.top；
    清空前缀：旧地址 vps-emby.o.hhxin.top 要能还原成 emby.o.hhxin.top。
    只在同一后缀下按子域标签判断，手填的其他域名绝不碰。
    """
    if not cur_host or not new_domain or cur_host == new_domain:
        return False
    label, _, rest = new_domain.partition(".")
    cur_label, _, cur_rest = cur_host.partition(".")
    if not rest or not cur_label or "." in cur_label or cur_rest != rest:
        return False
    p = slugify(prefix or "")
    if p:
        if label.startswith(p + "-"):
            return cur_host == f"{label[len(p) + 1:]}.{rest}"
        return False
    # 前缀为空：接受「<某个前缀>-<本名>」形态的旧自动域名
    return cur_label.endswith("-" + label)


def url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except Exception:
        return ""


def remap_frp_host(url: str, old_root: str, new_root: str) -> str:
    """把外网地址里的 `<子域>.<旧后缀>` 换成 `<子域>.<新后缀>`。

    只替换主机名后缀，scheme / 端口 / 路径 / 查询串原样保留；只认一层子域，
    `a.b.旧后缀` 这类深层主机不动，避免误伤别人的域名。
    """
    u = (url or "").strip()
    old = (old_root or "").strip().strip(".").lower()
    new = (new_root or "").strip().strip(".").lower()
    if not u or not old or not new or old == new:
        return u
    try:
        sp = urlsplit(u)
    except ValueError:
        return u
    host = (sp.hostname or "").lower()
    if not host.endswith("." + old):
        return u
    label = host[: -(len(old) + 1)]
    if not label or "." in label:
        return u
    netloc = f"{label}.{new}"
    if sp.port:
        netloc = f"{netloc}:{sp.port}"
    return sp._replace(netloc=netloc).geturl()


def remap_frp_port(url: str, root: str, new_port: int) -> str:
    """把 FRP 域名下的地址端口改成新的（443 时省掉端口）。"""
    u = (url or "").strip()
    root = (root or "").strip().strip(".").lower()
    if not u or not root:
        return u
    try:
        sp = urlsplit(u)
    except ValueError:
        return u
    if not (sp.hostname or "").lower().endswith("." + root):
        return u
    netloc = sp.hostname
    if sp.port and sp.port not in (80, 443):
        netloc = f"{netloc}:{sp.port}"
    if new_port and new_port not in (80, 443):
        netloc = f"{sp.hostname}:{new_port}"
    elif sp.port:
        netloc = sp.hostname
    return sp._replace(netloc=netloc).geturl()


def remap_frp_urls(items: list[dict], old_root: str, new_root: str) -> list[tuple]:
    """算出「换 FRP 域名后要改哪些卡片」，返回 [(卡片 id, 要更新的字段)]。

    只算不改，方便调用方先落库再应用；卡片外网地址是用户看得见的东西，
    换域名时如果不跟着改，卡片会一直指向已经不通的老域名。
    """
    out = []
    for it in items or []:
        patch = {}
        for k in ("url_wan", "url_frp"):
            cur = (it.get(k) or "").strip()
            nxt = remap_frp_host(cur, old_root, new_root)
            if nxt and nxt != cur:
                patch[k] = nxt
        if patch:
            out.append((it.get("id"), patch))
    return out


def url_port(url: str) -> int:
    try:
        u = urlsplit(url)
        if u.port:
            return u.port
        return 443 if u.scheme == "https" else 80
    except Exception:
        return 0


def build_wan_url(cfg: dict, domain: str) -> str:
    """卡片「外网地址」= 协议 + 域名 + 可选端口。

    端口有三种来源（2026-12-11 用户反馈：甲骨文上前面有 nginx 终结 443，卡片却带 :18443 点不开；
    NAS 上反代监听 666 时又确实需要带端口）：

    - `gw_wan_port` 留空 → 跟随监听端口（`gw_https_port` / `gw_http_port`），NAS 默认行为；
    - `gw_wan_port` = 0（或 none/-/off）→ **不写端口**，走 80/443，适合 VPS 上已有反代；
    - `gw_wan_port` = 数字 → 固定拼该端口。

    协议默认端口（https 443 / http 80）不拼后缀，避免 https://a.com:443 这种冗余。
    """
    scheme = (cfg.get("gw_wan_scheme") or "https").lower()
    if scheme not in ("http", "https"):
        scheme = "https"
    default_port = 443 if scheme == "https" else 80
    listen = int(cfg.get("gw_https_port") or 443) if scheme == "https" \
        else int(cfg.get("gw_http_port") or 80)
    raw = cfg.get("gw_wan_port", "")
    raw = "" if raw is None else str(raw).strip()
    if raw == "":
        port = listen
    elif raw.lower() in ("0", "none", "-", "off"):
        port = None
    else:
        try:
            port = int(raw)
        except ValueError:
            port = listen
    suffix = "" if port in (None, default_port) else f":{port}"
    return f"{scheme}://{domain}{suffix}"


class Gateway:
    def __init__(self, data_dir: str, cfg_fn, items_fn, log_fn=None, items_all_fn=None):
        self.data_dir = data_dir
        self.cfg_fn = cfg_fn
        self.items_fn = items_fn
        # 含隐藏卡片的全集：隐藏只表示「首页不显示」，不该把已配好的隧道拆掉。
        self.items_all_fn = items_all_fn or items_fn
        self.logs: list[str] = []
        self._log_fn = log_fn
        self.certs = CertStore(data_dir, log=self.log)
        self.waf = waf_mod.WAF(cfg_fn, log=self.log)
        self.proxy = ProxyEngine(self.routes, self.certs, log=self.log, waf=self.waf)
        self.frp = frpc.FrpManager(data_dir, log=self.log)
        self.ddns = ddns_mod.DdnsManager(data_dir, cfg_fn, log=self.log)
        self.started = False
        self._issue_lock = threading.Lock()
        self._renew_task: asyncio.Task | None = None
        self._frp_task: asyncio.Task | None = None
        self._last_issue: dict[str, dict] = {}
        # 卡片 id -> 最后一次探测到端口可连的时间戳（配合 FRP_DEAD_GRACE 去抖）
        self._alive_at: dict[str, float] = {}

    # ---------------------------------------------------------------- 日志
    def log(self, msg: str):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.logs.insert(0, line)
        del self.logs[120:]
        try:
            if self._log_fn:
                self._log_fn(msg)
        except Exception:
            pass

    # ---------------------------------------------------------------- 配置推导
    def cfg(self) -> dict:
        return self.cfg_fn() or {}

    def target_host(self) -> str:
        return (self.cfg().get("gw_target_host") or "").strip() or default_gateway_ip() or "127.0.0.1"

    def item_target(self, item: dict) -> tuple[str, int]:
        """从卡片的 url_lan 推出 (后端主机, 端口)。

        优先用卡片里写死的 IP/域名；模板 `{host}` 一律换成「容器看宿主机的地址」。
        """
        raw = (item.get("url_lan") or "").strip()
        if not raw:
            return "", 0
        raw = raw.replace("{scheme}://", "http://").replace("{host}", self.target_host())
        try:
            u = urlsplit(raw if "://" in raw else "http://" + raw)
        except Exception:
            return "", 0
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "https" else 80)
        if not host or host in ("localhost", "127.0.0.1"):
            host = self.target_host()
        return host, int(port)

    def upstream_scheme(self, item: dict, port: int) -> str:
        forced = (self.cfg().get("gw_upstream_scheme") or "").strip().lower()
        raw = (item.get("url_lan") or "").lower()
        if "https://" in raw:
            return "https"
        if forced in ("http", "https"):
            return forced
        return "https" if port in (443, 8443) else "http"

    def domain_for(self, item: dict, auto_only: bool = False) -> str:
        """auto_only=True 时忽略卡片里存的 proxy_domain，只按规则推「当前该用的域名」。

        用来识别卡片上存的是不是「自动生成的旧域名」——改子域前缀后要能把它迁走。
        """
        d = "" if auto_only else (item.get("proxy_domain") or "").strip().lower()
        if d:
            return d
        root = (self.cfg().get("gw_root_domain") or "").strip().strip(".").lower()
        if not root:
            return ""
        base = slugify(item.get("container_name") or "") or slugify(item.get("name") or "") or f"app-{item.get('id')}"
        base = sub_label(base, self.cfg().get("gw_sub_prefix") or "")
        return f"{base}.{root}"

    def frp_domain_for(self, item: dict) -> str:
        cfg = self.cfg()
        base = slugify(item.get("container_name") or "") or slugify(item.get("name") or "") or f"app-{item.get('id')}"
        sub_host = (cfg.get("frp_subdomain_host") or "").strip().strip(".").lower()
        root = (cfg.get("frp_domain") or "").strip().strip(".").lower()
        suffix = sub_host or root
        if not suffix:
            return ""
        prefix = cfg.get("frp_sub_prefix") or ""
        # 卡片上写的短域名（qb2 / emby2 这种）优先当隧道域名：
        # 用户看到的就是这个地址，隧道却按容器名生成的话，点卡片必然 404。
        host = url_host(item.get("url_wan") or "")
        if host.endswith("." + suffix):
            label = host[: -(len(suffix) + 1)]
            if label and "." not in label:
                if sub_label(label, prefix) == label:
                    return host
                base = label          # 旧域名还没带前缀：保留它的子域，套上前缀
        return f"{sub_label(base, prefix)}.{suffix}"

    def frp_url_for(self, item: dict) -> str:
        host = (item.get("url_frp") or "").strip()
        d = self.frp_domain_for(item)
        root = (self.cfg().get("frp_domain") or "").strip().strip(".").lower()
        if host:
            h = url_host(host)
            # 存在卡片里的 url_frp 是自动生成的，落在本 FRP 域名下却不等于隧道域名时
            # （比如卡片外网地址改过短域名），以隧道为准，否则链接和隧道会各说各话。
            if not (root and h.endswith("." + root)) or not d or h == d:
                return host
        if not d:
            return ""
        if not d:
            return ""
        cfg = self.cfg()
        scheme = (cfg.get("frp_scheme") or "http").lower()
        port = int(cfg.get("frp_vhost_https_port" if scheme == "https" else "frp_vhost_http_port") or (443 if scheme == "https" else 80))
        suffix = "" if (scheme == "https" and port == 443) or (scheme == "http" and port == 80) else f":{port}"
        return f"{scheme}://{d}{suffix}"

    # ---------------------------------------------------------------- 路由表
    def routes(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if not self.cfg().get("gw_enabled"):
            return out
        for it in self.items_fn() or []:
            host, port = self.item_target(it)
            domain = self.domain_for(it)
            if not (host and port and domain):
                continue
            scheme = self.upstream_scheme(it, port)
            out[domain] = f"{scheme}://{host}:{port}"
        return out

    def frp_proxies(self) -> list[dict]:
        out = []
        used: set[str] = set()
        used_domains: set[str] = set()
        cfg = self.cfg()
        sub_host = (cfg.get("frp_subdomain_host") or "").strip()
        # 这里用全集：隐藏卡片往往正是 postgres / redis / 管理口这种「不想上首页
        # 但需要在外面访问」的服务，之前用可见集合导致它们的隧道被静默拆掉。
        for it in self.items_all_fn() or []:
            host, port = self.item_target(it)
            if not (host and port):
                continue
            # 目标端口没人监听就别建隧道：以前容器停了/删了，隧道照样挂着，
            # 外网访问就是一座「404 墓碑」，用户根本分不清是没配好还是服务挂了。
            # 只把「连接被拒」当死掉（超时/DNS 抖动不算），服务起来下一轮自动补回。
            key = str(it.get("id") or "")
            if _target_listening(host, port):
                self._alive_at[key] = time.time()
            elif time.time() - self._alive_at.get(key, 0.0) < FRP_DEAD_GRACE:
                # 宽限期内：保留隧道（frps 返 502），避免容器重建时摘了又加、每次全量重启
                pass
            else:
                continue
            d = self.frp_domain_for(it)
            if not d:
                continue
            if d in used_domains:      # 两张卡片写了同一个域名 → 第二张退回容器名
                base_name = slugify(it.get("container_name") or "") or slugify(it.get("name") or "") or f"app-{it.get('id')}"
                base_name = sub_label(base_name, cfg.get("frp_sub_prefix") or "")
                suffix = (cfg.get("frp_subdomain_host") or cfg.get("frp_domain") or "").strip().strip(".").lower()
                if suffix:
                    d = f"{base_name}.{suffix}"
            if d in used_domains:
                continue
            used_domains.add(d)
            base = d.split(".")[0]
            # proxy 名必须唯一：同一个容器可能被建了两张卡片（比如内外网分开），
            # 重名会让 frpc 直接报 "proxy name already exists" 并整份配置失效。
            prefix = (cfg.get("frp_name_prefix") or "").strip()
            name = slugify(it.get("container_name") or "") or f"app-{it.get('id')}"
            name = f"{prefix}{name}"
            if name in used:
                name = f"{name}-{it.get('id')}"
            used.add(name)
            p = {"name": name, "local_ip": host, "local_port": port}
            if sub_host:
                p["subdomain"] = base
            else:
                p["domain"] = d
            out.append(p)
            # 别名：卡片用短域名（qb2）时，容器名那条（qbittorrent）也留一条隧道，
            # 老书签/分享链接不会因为改名而失效。
            suffix = (sub_host or (cfg.get("frp_domain") or "")).strip().strip(".").lower()
            # 手动建的卡片没有 container_name，slug 就是空串，拼出来是 ".o.hhxin.top"
            # 这种「没有子域」的域名 —— frps 收到会整份配置拒收。没有 slug 就不建别名。
            slug = slugify(it.get("container_name") or "")
            if slug:
                slug = sub_label(slug, cfg.get("frp_sub_prefix") or "")
            alias = f"{slug}.{suffix}" if (suffix and slug) else ""
            if alias and alias != d and alias not in used_domains:
                used_domains.add(alias)
                aname = f"{name}-alt"
                if aname in used:
                    aname = f"{aname}-{it.get('id')}"
                used.add(aname)
                ap = {"name": aname, "local_ip": host, "local_port": port}
                if sub_host:
                    ap["subdomain"] = alias.split(".")[0]
                else:
                    ap["domain"] = alias
                out.append(ap)
        return out

    # ---------------------------------------------------------------- 生命周期
    async def start(self):
        if self.started:
            return
        self.started = True
        cfg = self.cfg()
        if cfg.get("gw_enabled"):
            await self.proxy.start(int(cfg.get("gw_http_port") or 8081), int(cfg.get("gw_https_port") or 0))
        self.frp.apply(cfg, self.frp_proxies())
        if cfg.get("ddns_enabled"):
            self.ddns.start()
        self._renew_task = asyncio.create_task(self._renew_loop())
        self._frp_task = asyncio.create_task(self._frp_loop())
        self.log("网关服务已就绪")

    async def stop(self):
        self.started = False
        await self.proxy.stop()
        await self.ddns.stop()
        self.frp.stop()
        if self._frp_task:
            self._frp_task.cancel()
            try:
                await self._frp_task
            except BaseException:
                pass
            self._frp_task = None
        if self._renew_task:
            self._renew_task.cancel()
            try:
                await self._renew_task
            except BaseException:      # CancelledError 是 BaseException，别用 Exception 吞
                pass
            self._renew_task = None

    async def reload_all(self):
        """设置改完调这个：监听端口、路由、frpc 全部按新配置重来。"""
        cfg = self.cfg()
        await self.proxy.stop()
        if cfg.get("gw_enabled"):
            await self.proxy.start(int(cfg.get("gw_http_port") or 8081), int(cfg.get("gw_https_port") or 0))
        if cfg.get("ddns_enabled"):
            self.ddns.start()
        else:
            await self.ddns.stop()
        self.frp.apply(cfg, self.frp_proxies())
        self.log("网关已按新配置重载")

    # ---------------------------------------------------------------- 证书
    async def issue_cert(self, domains: list[str], name: str = "", force: bool = False,
                         env: str = "") -> dict:
        """签发证书（阻塞操作丢线程里跑，别卡住 FastAPI 事件循环）。"""
        domains = [d.strip().lower() for d in domains if d and d.strip()]
        if not domains:
            raise ValueError("没有域名")
        cfg = self.cfg()
        name = name or safe_name(domains)
        if not force:
            e = self.certs.find_for(name)
            if e and e.get("exists") and not e.get("expired") and e.get("days_left", 0) > 20:
                return {"ok": True, "skipped": True, "name": name,
                        "days_left": e.get("days_left"), "message": "证书还有效，跳过签发"}

        def _run():
            with self._issue_lock:
                prov = dnsprov.get_provider(cfg.get("dns_provider"), cfg.get("dns_creds") or {})
                cli = acme_mod.AcmeClient(env=env or cfg.get("gw_acme_env") or "letsencrypt",
                                          email=cfg.get("gw_acme_email") or "",
                                          data_dir=self.data_dir,
                                          directory_url=cfg.get("gw_acme_dir") or "",
                                          insecure=bool(cfg.get("gw_acme_insecure")))
                res = cli.issue(domains, challenge="dns-01", provider=prov,
                                prop_wait=float(cfg.get("gw_dns_wait") or 8),
                                log=self.log)
                self.certs.save(domains, res["cert"], res["key"], res["not_after"],
                                env=env or cfg.get("gw_acme_env") or "letsencrypt", name=name)
                return res

        try:
            res = await asyncio.to_thread(_run)
            out = {"ok": True, "name": name, "domains": domains,
                   "not_after": res["not_after"],
                   "days_left": max(0, int((res["not_after"] - time.time()) // 86400))}
            self._last_issue[name] = {**out, "at": int(time.time())}
            return out
        except Exception as e:
            self._last_issue[name] = {"ok": False, "name": name, "domains": domains,
                                      "error": str(e)[:400], "at": int(time.time())}
            return {"ok": False, "name": name, "error": str(e)[:400]}

    def issue_cert_sync(self, domains: list[str], name: str = "", force: bool = False) -> dict:
        """同步版 issue_cert：给「远程节点部署」这类线程池里的调用方用。"""
        import asyncio
        return asyncio.run(self.issue_cert(domains, name=name, force=force))

    def cert_for_domain(self, domain: str) -> dict | None:
        for e in self.certs.entries():
            for d in e.get("domains") or []:
                if d == domain or (d.startswith("*.") and domain.endswith(d[1:])):
                    return e
        return None

    async def ensure_cert_for(self, domain: str) -> dict:
        """给某个域名准备证书：优先复用通配符，没有再单独签。"""
        cfg = self.cfg()
        if not cfg.get("gw_auto_cert"):
            return {"ok": True, "skipped": True, "message": "自动证书已关闭"}
        if not domain:
            return {"ok": False, "error": "域名为空"}
        hit = self.cert_for_domain(domain)
        if hit and hit.get("exists") and not hit.get("expired") and hit.get("days_left", 0) > 20:
            return {"ok": True, "skipped": True, "name": hit["name"], "days_left": hit.get("days_left")}
        root = (cfg.get("gw_root_domain") or "").strip().strip(".").lower()
        if cfg.get("gw_wildcard", True) and root and domain.endswith("." + root):
            return await self.issue_cert([f"*.{root}", root], name=safe_name([f"*.{root}"]))
        return await self.issue_cert([domain])

    async def _frp_loop(self):
        """frpc 自愈：进程挂了或者卡片/端口变了，45 秒内自己纠正回来。

        为什么需要它（2026-10-26 的真实事故）：容器刚重建时 docker inspect 还没
        把端口映射全部吐出来，自动扫描把「导航页」自己的卡片读成了网关端口，
        frpc 配置跟着写成 172.28.0.1:8081 —— 而网关当时没开，8081 没人监听，
        于是 https://navpage.o.hhxin.top 直接 404。卡片随后被扫描修正，但 frpc
        配置只在有人点「重载」时才重写，隧道就一直是坏的。
        现在每 45 秒对比一次「按当前卡片生成的配置」和「已生效的配置」，
        不一致就重写并重启 frpc（apply 内部只在文本变了或进程死了才动它）。
        """
        await asyncio.sleep(45)
        while True:
            try:
                cfg = self.cfg()
                if cfg.get("frp_enabled"):
                    self.frp.apply(cfg, self.frp_proxies())
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log(f"frpc 自愈循环异常：{e}")
            await asyncio.sleep(45)

    async def _renew_loop(self):
        await asyncio.sleep(30)
        while True:
            try:
                cfg = self.cfg()
                days = int(cfg.get("gw_cert_days") or 30)
                for e in self.certs.entries():
                    if not e.get("exists"):
                        continue
                    if self.certs.due_for_renew(e["name"], days):
                        self.log(f"证书 {e['name']} 剩余 {e.get('days_left')} 天，开始续期")
                        await self.issue_cert(e.get("domains") or [e["name"]], name=e["name"], force=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log(f"续期循环异常：{e}")
            await asyncio.sleep(6 * 3600)

    # ---------------------------------------------------------------- 卡片联动
    def item_addresses(self, item: dict) -> dict:
        domain = self.domain_for(item)
        frp_url = self.frp_url_for(item)
        wan = build_wan_url(self.cfg(), domain) if domain else ""
        return {"proxy_domain": domain, "url_wan": wan, "url_frp": frp_url}

    async def sync_item(self, item: dict, issue: bool = True) -> dict:
        """给一张卡片补齐反代域名 / 外网地址 / FRP 地址。

        **只补空，不覆盖用户已有的地址**（2026-10-25 关键修正）：
        线上很多卡片的外网地址是手填的（比如 *.o.hhxin.top 走甲骨文的反代），
        如果同步时无条件重写，一开「自动反代」就会把这 70 多条全冲掉。
        只有当已有外网地址的主机名正好等于我们要生成的那个域名（说明它本来就是自动生成的）
        时，才允许更新（比如根域名改了端口）。
        """
        cfg = self.cfg()
        cur_pd = (item.get("proxy_domain") or "").strip()
        auto_domain = self.domain_for(item, auto_only=True)
        # 卡片里存的是自动生成的域名（老前缀或没前缀）→ 跟着当前前缀重算；手填域名不动。
        pd_is_auto = bool(cur_pd) and bool(auto_domain) and (
            cur_pd == auto_domain or _is_auto_domain(cur_pd, auto_domain, cfg.get("gw_sub_prefix") or ""))
        work = item
        if pd_is_auto and auto_domain != cur_pd:
            work = dict(item)
            work["proxy_domain"] = auto_domain
        addr = self.item_addresses(work)
        cur_wan = (item.get("url_wan") or "").strip()
        cur_frp = (item.get("url_frp") or "").strip()
        patch = {}
        if addr["proxy_domain"] and (not cur_pd or pd_is_auto):
            if addr["proxy_domain"] != cur_pd:
                patch["proxy_domain"] = addr["proxy_domain"]
        wan_auto = (url_host(cur_wan) == addr["proxy_domain"]
                    or _is_auto_domain(url_host(cur_wan), addr["proxy_domain"], cfg.get("gw_sub_prefix") or ""))
        if addr["url_wan"] and (not cur_wan or wan_auto):
            if addr["url_wan"] != cur_wan:
                patch["url_wan"] = addr["url_wan"]
        # FRP 地址只给「真有内网目标」的卡片：
        # 纯外链书签卡（Github / 淘宝 / DockerHub 这种）url_lan 是空的，
        # 之前照样给它们套 app-68.<根域名> 之类的域名，结果首页挂一堆
        # 永远 404 的 FRP 链接（2026-10-26 实测 26 个 404 全来自这里）。
        thost, tport = self.item_target(item)
        live = _target_listening(thost, tport) if (thost and tport) else False
        has_target = bool(thost and tport)
        # 只认「落在本 FRP 域名后缀下」的地址才算自动生成的：
        # frp_url_for 对非本后缀的手填地址会原样返回，不加上这个判断的话
        # 手填的 FRP 外链会被当成自动地址、服务一停就被清空（与上面「手填的不动」相悖）。
        frp_suffix = ((cfg.get("frp_subdomain_host") or cfg.get("frp_domain") or "").strip().strip(".").lower())
        auto_frp = (bool(cur_frp) and bool(frp_suffix)
                    and url_host(cur_frp).endswith("." + frp_suffix)
                    and (url_host(cur_frp) == url_host(addr["url_frp"] or "")
                         or _is_auto_domain(url_host(cur_frp), url_host(addr["url_frp"] or ""),
                                            cfg.get("frp_sub_prefix") or "")))
        if addr["url_frp"] and has_target and live and (not cur_frp or auto_frp):
            if addr["url_frp"] != cur_frp:
                patch["url_frp"] = addr["url_frp"]
        # 服务没起来（端口拒绝）→ 把自动生成的 FRP 地址摘掉，别在首页留一座打不开的墓碑。
        # 手填的地址不动：那是你自己挑的域名，停一会儿服务不该被系统清掉。
        elif cur_frp and auto_frp and not live:
            patch["url_frp"] = ""
        out = {"id": item.get("id"), "patch": patch, "cert": None}
        if issue and addr["proxy_domain"]:
            out["cert"] = await self.ensure_cert_for(addr["proxy_domain"])
        return out

    async def sync_all(self, issue: bool = True) -> dict:
        items = self.items_fn() or []
        changed, certs, seen = [], [], set()
        # 最多跑 2 轮：第 1 轮改完 url_wan 后，FRP 域名（会参考 url_wan）第 2 轮才收敛，
        # 例如清空子域前缀时要两轮才能把 url_wan / url_frp 都还原。
        for _round in range(2):
            round_changed = False
            for it in items:
                r = await self.sync_item(it, issue=issue)
                if r["patch"]:
                    round_changed = True
                    key = (r["id"], tuple(sorted(r["patch"].items())))
                    if key not in seen:
                        seen.add(key)
                        changed.append(r["patch"])
                    # 让下一轮（以及同轮后续判断）看到更新后的卡片
                    it.update(r["patch"])
                if r.get("cert") and _round == 0:
                    certs.append(r["cert"])
            if not round_changed:
                break
        self.frp.apply(self.cfg(), self.frp_proxies())
        return {"total": len(items), "changed": changed, "certs": certs}

    # ---------------------------------------------------------------- 状态
    def status(self) -> dict:
        cfg = self.cfg()
        certs = self.certs.entries()
        certs.sort(key=lambda e: e.get("name") or "")
        frp_st = self.frp.status()
        return {
            "enabled": bool(cfg.get("gw_enabled")),
            "http_port": int(cfg.get("gw_http_port") or 0),
            "https_port": int(cfg.get("gw_https_port") or 0),
            "root_domain": cfg.get("gw_root_domain") or "",
            "target_host": self.target_host(),
            "wan_scheme": cfg.get("gw_wan_scheme") or "https",
            "auto_proxy": bool(cfg.get("gw_auto_proxy")),
            "auto_cert": bool(cfg.get("gw_auto_cert")),
            "wildcard": bool(cfg.get("gw_wildcard", True)),
            "acme_email": cfg.get("gw_acme_email") or "",
            "acme_env": cfg.get("gw_acme_env") or "letsencrypt",
            "dns_provider": cfg.get("dns_provider") or "",
            "dns_configured": bool((cfg.get("dns_creds") or {}) and cfg.get("dns_provider")),
            "proxy": self.proxy.status(),
            "waf": self.waf.status(),
            "certs": certs,
            "frp": {**frp_st, "enabled": bool(cfg.get("frp_enabled")),
                    "server": cfg.get("frp_server") or "",
                    "server_port": int(cfg.get("frp_port") or 7000),
                    "domain": cfg.get("frp_subdomain_host") or cfg.get("frp_domain") or "",
                    "proxy_count": len(self.frp_proxies())},
            "ddns": self.ddns.status(),
            "route_count": len(self.routes()),
            "logs": self.logs[:40],
            "last_issue": list(self._last_issue.values())[-5:],
        }


_gw: Gateway | None = None


def configure(data_dir: str, cfg_fn, items_fn, log_fn=None, items_all_fn=None) -> Gateway:
    global _gw
    _gw = Gateway(data_dir, cfg_fn, items_fn, log_fn, items_all_fn)
    return _gw


def instance() -> Gateway | None:
    return _gw
