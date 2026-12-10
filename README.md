# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.0.1`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn ve Nginx
- **Panel portu:** TCP 8091

## v1.0.1

- Türkçe karakterleri bozan içerik hatası düzeltildi.
- Kurulum betiğinin satır sonları UTF-8/Linux uyumlu hale getirildi.
- Panel, sürüm bilgisini dinamik gösterir.

## v1.0.0 kapsamı

Bu başlangıç sürümü yönetici hesabı ve güvenli panel temelini sağlar:

- İlk açılışta yönetici hesabı oluşturma
- En az 12 karakterli parola ve CSRF koruması
- Oturum açma, kapatma ve oturum korumalı başlangıç paneli
- Sağlık kontrolü: `/health`
- Debian 12/13 için systemd ve Nginx yapılandırması

Film, dizi, indirme, dönüştürme ve canlı yayın modülleri sonraki sürümlerde eklenecektir.

## GitHub üzerinden kurulum

Depo herkese açıktır. Debian sunucusunda:

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.0.1.tar.gz -o SeloVideoManager-v1.0.1.tar.gz
tar -xzf SeloVideoManager-v1.0.1.tar.gz
cd SeloVideoManager-1.0.1
sudo bash install.sh
```

Kurulum uygulamayı `/opt/selovideomanager` altına kopyalar, `selovideomanager` systemd servisini oluşturur ve Nginx'i 8091 portunda yapılandırır. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Yönetici panelini kalıcı kullanmadan önce alan adı, HTTPS ve güvenlik duvarı erişimini yapılandırın. Üretim ortamında `SECRET_KEY` kurulum betiği tarafından rastgele oluşturulur; gerçek anahtarları GitHub'a eklemeyin.
