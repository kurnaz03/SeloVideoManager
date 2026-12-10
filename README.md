# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.2.4`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn, Nginx ve FFmpeg
- **Panel portu:** TCP 8091

## v1.2.4

- Dizi detay sayfasından dizinin kategorisi değiştirilebilir veya dizi silinebilir.
- Dizi silindiğinde yalnızca ona bağlı sezon kayıtları da kaldırılır.
- Silme işlemi onay penceresiyle korunur.

## v1.2.4

- Dizi kategori sayfasına görünür **Dizi ekle** düğmesi eklendi.
- Dizi adı yazarken TMDB önerileri listelenir; seçilen dizi ve TMDB’de bulunan sezonlar eklenir.
- Dizi detay sayfasından sezonlar elle oluşturulabilir.

## v1.2.2

- Dizi arama alanında TMDB önerileri yazarken anlık görünür.
- TMDB’den gelen sezon bilgileri diziyle birlikte kaydedilir.
- Dizi detay sayfasından sezon adı, numarası, bölüm sayısı, yayın tarihi ve açıklaması elle eklenebilir.
- Dizi ve sezon oluşturma ekranları mobil ve tablet kullanımına uyumludur.

## v1.2.0

- TMDB API ayarları doğrulanarak kaydedilir.
- Dizi kategorileri oluşturulabilir, düzenlenebilir ve silinebilir.
- TMDB’den dizi arama, dizi kaydı oluşturma ve sezon bilgilerini alma eklendi.
- Film kategorileri için düzenleme ve silme işlemleri eklendi.
- Medya klasörü otomatik eşitlenir; yeni videolar film kütüphanesinde listelenir.
- Açık Xtream Codes V2 görünümü ve turkuaz-mavi vurgu teması eklendi.

## v1.1.0

- Video klasörü taranıp medya dosyaları kataloglanabilir.
- Dosya adı, boyut, süre, çözünürlük ve format ffprobe ile okunur.
- Film adı, yıl ve kategori bilgileri panelden düzenlenebilir.
- Panel telefon ve tablet ekranlarına uyumludur.

## Yeni Debian kurulumu

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.2.4.tar.gz -o SeloVideoManager-v1.2.4.tar.gz
tar -xzf SeloVideoManager-v1.2.4.tar.gz
cd SeloVideoManager-1.2.3
sudo bash install.sh
```

Kurulum `/opt/selovideomanager` altında uygulamayı, systemd servisini, Nginx'i ve HTTPS yardımcısını hazırlar. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## Mevcut sunucuyu güncelleme

Panelde **Güncellemeler** sayfasından v1.2.4 sürümünü yükleyin. Güncelleme mevcut uygulama veritabanını, `.env` dosyasını ve medya dosyalarını korur.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Gerçek `SECRET_KEY`, `.env` ve veritabanı dosyalarını GitHub'a eklemeyin.
