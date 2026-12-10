# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.0.7`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn ve Nginx
- **Panel portu:** TCP 8091

## v1.0.7

- Sunucular sayfasında işletim sistemi, işlemci, bellek ve disk bilgileri gösterilir.
- Panelden alan adı girerek Let's Encrypt HTTPS sertifikası kurulabilir.
- HTTPS ayarları sınırlı bir systemd yardımcısı üzerinden uygulanır; uygulama hesabına genel sudo yetkisi verilmez.
- Nginx HTTPS yönlendirmesi, sertifika yenileme ve güvenli oturum çerezi yapılandırılır.
- HTTPS kurulum aşamaları sayfada anlık görünür.

## Yeni Debian kurulumu

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.0.7.tar.gz -o SeloVideoManager-v1.0.7.tar.gz
tar -xzf SeloVideoManager-v1.0.7.tar.gz
cd SeloVideoManager-1.0.7
sudo bash install.sh
```

Kurulum `/opt/selovideomanager` altında uygulamayı, systemd servisini, Nginx'i ve HTTPS yardımcısını hazırlar. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## Mevcut v1.0.6 sunucusunu güncelleme

Önce panelde **Güncellemeler** sayfasından v1.0.7'yi yükleyin. Ardından PuTTY'de root hesabıyla şu komutu bir kez çalıştırın:

```bash
bash /opt/selovideomanager/selovideomanager/deploy/install_https_helper.sh
```

Komut certbot'u ve HTTPS isteğini uygulayan sınırlı systemd yardımcısını kurar. Bundan sonra panelde **Sunucular** sayfasını açın:

1. Alan adının DNS A kaydını `94.23.217.55` adresine yönlendirin.
2. Sunucu güvenlik duvarında TCP 80 ve 443 bağlantılarına izin verin.
3. Alan adını girip DNS ve Let's Encrypt onay kutularını işaretleyin, sonra HTTPS kurulumunu başlatın.

Sertifika alındığında panel HTTPS adresine yönlendirilir ve 8091 adresi de HTTPS'e yönlendirir. Bu kurulum uygulama veritabanına veya medya dosyalarına dokunmaz.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Gerçek `SECRET_KEY`, `.env` ve veritabanı dosyalarını GitHub'a eklemeyin.
