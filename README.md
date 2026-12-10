# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.1.0`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn, Nginx ve FFmpeg
- **Panel portu:** TCP 8091

## v1.1.0

- Filmler sayfası eklendi; medya klasöründeki video dosyaları taranıp kataloglanabilir.
- Dosya adı, boyut, süre, çözünürlük ve format ffprobe ile okunur.
- Film adı, yıl ve kategori bilgileri panelden düzenlenebilir.
- Arama, kategori ve dosya durumu filtreleri ile sayfalama eklendi.
- Tarama ilerlemesi panelde anlık gösterilir; kaynak video dosyaları değiştirilmez veya silinmez.
- Film bilgileri uygulama veritabanında saklanır; yeniden taramada düzenlenmiş ad ve kategoriler korunur.
- Yeni lacivert-turkuaz panel teması telefon ve tablet ekranlarına uyumludur.

## v1.0.9

- Panel arayüzü lacivert ve turkuaz ağırlıklı yeni temaya geçirildi.
- Dashboard, depolama, sunucular ve güncellemeler için ortak gezinme menüsü eklendi.
- Dashboard medya klasörü, boş alan ve kullanım oranını gösterir.
- Tablet ve mobil ekranlarda açılır gezinme menüsü ve esnek kart düzeni kullanılır.

## Yeni Debian kurulumu

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.1.0.tar.gz -o SeloVideoManager-v1.1.0.tar.gz
tar -xzf SeloVideoManager-v1.1.0.tar.gz
cd SeloVideoManager-1.1.0
sudo bash install.sh
```

Kurulum `/opt/selovideomanager` altında uygulamayı, systemd servisini, Nginx'i ve HTTPS yardımcısını hazırlar. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## Mevcut sunucuyu güncelleme

Panelde **Güncellemeler** sayfasından v1.1.0'ı yükleyin. Güncelleme mevcut uygulama veritabanını, `.env` dosyasını ve medya dosyalarını korur. Film taraması, **Depolama** sayfasında seçilmiş medya klasörünü okur.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Gerçek `SECRET_KEY`, `.env` ve veritabanı dosyalarını GitHub'a eklemeyin.
