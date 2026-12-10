# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.0.9`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn ve Nginx
- **Panel portu:** TCP 8091

## v1.0.9

- Panel arayüzü lacivert ve turkuaz ağırlıklı yeni temaya geçirildi.
- Yönetim menüsü dashboard, depolama, sunucular ve güncellemeler arasında ortak hale getirildi.
- Dashboard depolama klasörü, boş alan ve kullanım oranını gösterir.
- Tablet ve mobil ekranlarda açılır gezinme menüsü ve tek sütunlu kart düzeni kullanılır.
- Harici yazı tipi servisi kullanılmaz; tema sistem yazı tipleriyle çalışır.

## v1.0.8

- Depolama sayfası eklendi.
- Medya klasörü panelden seçilip kaydedilebilir.
- Kaydederken klasör oluşturulur ve geçici dosyayla yazma izni doğrulanır.
- Seçilen diskin toplam ve boş alanı gösterilir.
- Medya yolu SQLite ayarlarında saklanır ve panel ana sayfasında gösterilir.
- Sunucular sayfası HTTPS ayarlarını korur.

## v1.0.7

- Sunucular sayfasında işletim sistemi, işlemci, bellek ve disk bilgileri gösterilir.
- Panelden alan adı girerek Let's Encrypt HTTPS sertifikası kurulabilir.
- HTTPS ayarları sınırlı bir systemd yardımcısı üzerinden uygulanır; uygulama hesabına genel sudo yetkisi verilmez.
- Nginx HTTPS yönlendirmesi, sertifika yenileme ve güvenli oturum çerezi yapılandırılır.

## Yeni Debian kurulumu

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.0.9.tar.gz -o SeloVideoManager-v1.0.9.tar.gz
tar -xzf SeloVideoManager-v1.0.9.tar.gz
cd SeloVideoManager-1.0.9
sudo bash install.sh
```

Kurulum `/opt/selovideomanager` altında uygulamayı, systemd servisini, Nginx'i ve HTTPS yardımcısını hazırlar. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## Mevcut sunucuyu güncelleme

Panelde **Güncellemeler** sayfasından v1.0.9'u yükleyin. Güncelleme mevcut uygulama veritabanını ve `.env` dosyasını korur.

Güncelleme bitince **Depolama** sayfasında medya klasörünü ayarlayın. Kayıt işlemi klasörü oluşturur ve geçici bir dosyayla yazma iznini doğrular. Medya yolu SQLite ayarlarında saklanır. Güncellemeler medya dosyalarını silmez veya değiştirmez.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Gerçek `SECRET_KEY`, `.env` ve veritabanı dosyalarını GitHub'a eklemeyin.
