# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.2.2`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn, Nginx ve FFmpeg
- **Panel portu:** TCP 8091

## v1.2.2

- Dizi arama alanında TMDB önerileri yazarken anlık görünür.
- TMDB’den dizi eklenince bulunan sezonlar içe aktarılır; dizi sayfasından ek sezonlar elle oluşturulabilir.
- Dizi arama betiğinin sayfaya yerleşimi düzeltildi.

## v1.2.2

- Dizi adı yazılırken TMDB eşleşmeleri anlık öneri olarak gösterilir.
- Seçilen TMDB dizisi ve mevcut sezon bilgileri kataloğa eklenir.
- Dizi detay sayfasından sezon adı, numarası, bölüm sayısı, yayın tarihi ve açıklaması elle eklenebilir.
- Dizi ve sezon oluşturma ekranları mobil ve tablet kullanımına uyumludur.

## v1.2.0

- Filmler sayfasından üst özet ve geniş tarama durum paneli kaldırıldı.
- Medya tarama düğmesi arama filtrelerinin yanına alındı; kategori sayfasına sol menüden ulaşılır.
- Tarama devam ederken tamamlanma sonrası film listesi otomatik yenilenir.

- Sayfa zeminleri beyaz kaldı; turkuaz-mavi geçişli vurgu rengi eklendi.
- Butonlar, seçili menü, ikonlar ve ilerleme çizgileri yeni tona uyarlandı.

## v1.1.2

- Dashboard, açık Xtream Codes V2 yönetim düzenine uyarlandı.
- Film, kategori, medya alanı ve sunucu özetleri eklendi.
- CPU yükü, RAM, medya diski, son işlemler ve son eklenen filmler gösterilir.
- Gösterge paneli telefon ve tablet ekranlarına uyumludur.

## v1.1.1

- Film kategorileri için ayrı yönetim sayfası eklendi.
- Kayıtlı kategoriler ve kategori başına film sayısı listelenir.
- Filmler sayfasındaki kategori oluşturma alanı yeni sayfaya taşındı.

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

## v1.2.0

- Film klasörü otomatik olarak eşitlenir; yeni videolar kütüphanede listelenir.
- Eşitleme ilk açılışta başlar ve panel açıkken beş dakikada bir kontrol edilir.
- Değişmeyen medya dosyalarının teknik bilgileri yeniden okunmaz.

## v1.2.0

- Film kategorileri sayfasına düzenleme ve silme işlemleri eklendi.
- Kategori silindiğinde filmler korunur ve Kategorisiz olarak kalır.

## v1.2.0

- TMDB API ayarları eklendi; anahtar kaydedilmeden önce doğrulanır.
- Dizi kategorileri oluşturma, düzenleme ve silme eklendi.
- TMDB’den dizi arama, dizi kaydı oluşturma ve sezon bilgilerini alma eklendi.
- Dizi ve sezon posterleri, tarihler ve bölüm sayıları listelenir.
- TMDB kaynak bildirimi eklendi.

## Yeni Debian kurulumu

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.2.2.tar.gz -o SeloVideoManager-v1.2.0.tar.gz
tar -xzf SeloVideoManager-v1.2.0.tar.gz
cd SeloVideoManager-1.2.2
sudo bash install.sh
```

Kurulum `/opt/selovideomanager` altında uygulamayı, systemd servisini, Nginx'i ve HTTPS yardımcısını hazırlar. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## Mevcut sunucuyu güncelleme

Panelde **Güncellemeler** sayfasından v1.2.0'ü yükleyin. Güncelleme mevcut uygulama veritabanını, `.env` dosyasını ve medya dosyalarını korur. Film taraması, **Depolama** sayfasında seçilmiş medya klasörünü okur.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Gerçek `SECRET_KEY`, `.env` ve veritabanı dosyalarını GitHub'a eklemeyin.
