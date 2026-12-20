"""HTTP transport that connects only to validated public addresses."""
import http.client
import ipaddress
import socket
import urllib.request
from urllib.parse import urlsplit


def addresses(host, port):
    try:
        result = list(dict.fromkeys(x[4][0] for x in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        if not result or any(not ipaddress.ip_address(x.split("%", 1)[0]).is_global for x in result):
            raise ValueError()
        return result
    except (OSError, ValueError):
        raise ValueError("İndirme sunucusu genel bir ağ adresi değil.") from None


def validate(url, https_only=False):
    try:
        p = urlsplit(url)
        port = p.port
        host = p.hostname
    except (TypeError, ValueError):
        raise ValueError("İndirme sunucusunun adres biçimi geçersiz.") from None
    if p.scheme not in ({"https"} if https_only else {"http", "https"}):
        raise ValueError("Ddownload güvenli HTTPS indirme adresi döndürmedi." if https_only else "İndirme protokolü geçersiz.")
    allowed_ports = (None, 443, 183) if https_only else (None, 80, 443, 183)
    if not host or p.username or p.password or port not in allowed_ports:
        raise ValueError("İndirme sunucusunun adresi veya portu desteklenmiyor.")
    addresses(host, port or (443 if p.scheme == "https" else 80))


class PublicHTTP(http.client.HTTPConnection):
    def connect(self):
        for address in addresses(self.host, self.port)[:4]:
            try:
                self.sock = socket.create_connection((address, self.port), self.timeout, self.source_address)
                return
            except OSError:
                continue
        raise OSError("İndirme sunucusuna bağlanılamadı.")


class PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        for address in addresses(self.host, self.port)[:4]:
            try:
                sock = socket.create_connection((address, self.port), self.timeout, self.source_address)
                try:
                    self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                except Exception:
                    sock.close()
                    raise
                return
            except OSError:
                continue
        raise OSError("İndirme sunucusuna bağlanılamadı.")


class HTTP(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(PublicHTTP, request)


class HTTPS(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(PublicHTTPS, request, context=self._context)


def opener(https_only=False):
    class Redirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, message, headers, url):
            validate(url, https_only)
            return super().redirect_request(request, fp, code, message, headers, url)
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), HTTP(), HTTPS(), Redirect())
