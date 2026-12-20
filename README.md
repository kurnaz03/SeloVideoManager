# SeloVideoManager

## v1.9.76

- YouTube tarayıcısı panelden başlatılır ve bağlantı hazır olana kadar beklenir.
- Boş sekmeden sonra YouTube yeniden açılır. Tarayıcı profili korunur.
- Kurulum ve günlük kontrol komutları YouTube oturumu sayfasında gösterilir.

Flask tabanlı video yönetim paneli.

## v1.9.75

- Denge ajanı NVIDIA, AMD ve Intel GPU’ları birlikte algılar ve gerekli Debian paketlerini kurar.
- Ajan, NVENC ve VA-API için kısa FFmpeg kodlama testleri yapar. Sonuçlar sunucu bilgilerinde görünür.
- Kayıtlı SSH parmak izi kimlik doğrulamadan önce kontrol edilir.
- Ajanın GPU aygıtlarına erişimi için mevcut render ve video grupları kullanılır.

Mevcut denge sunucularına yeni ajanı uygulamak için Sunucular sayfasından **Ajanı güncelle** seçeneğini kullanın. Sürücü kurulumu başarısız olursa işlem günlüğünü kontrol edin. NVIDIA sürücüsü için yeniden başlatma gerekebilir.

## v1.4.0

- İndirici iki sütunlu düzene geçti: solda kaynak ve kayıt hedefi, sağda canlı indirme kuyruğu.
- YouTube ve doğrudan HTTP/HTTPS video bağlantıları desteklenir.
- Film veya dizi kategorisi seçilebilir; dosya seçilen medya dizini altında saklanır.
- Kuyruk sunucuda tek indirme işçisiyle FIFO sırada çalışır; bir iş tamamlanınca sıradaki otomatik başlar.
- Dizi indirmeleri, seçilen dizi kategorisine göre kaydedilir ve daha sonra sezon/bölümle eşleştirilebilir.

## v1.3.0

- YouTube video bağlantıları için tek aktif iş kuyruğu ve ilerleme takibi eklendi.
- İndirilen dosyalar seçili medya klasöründeki `YouTube Downloads` dizinine kaydedilir.
- Ayarlar sayfasına sunucu tarayıcısında YouTube oturumu açma ve çerez aktarımı eklendi.
- Oturum çerezleri şifrelenmiş olarak saklanır ve `yt-dlp` indirmelerinde kullanılır.
- Debian kurucusu Chromium tabanlı özel sunucu tarayıcısını hazırlar.

Mevcut sunucuda güncellemeden sonra sunucu tarayıcısını bir kez root olarak kurun:

```bash
sudo bash /opt/selovideomanager/selovideomanager/deploy/install_youtube_session.sh
```

Ardından panelde **Ayarlar → YouTube oturumu** sayfasını açın ve giriş yapın.

- **Sürüm:** `1.9.75`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn, Nginx ve FFmpeg
- **Panel portu:** TCP 8091

## v1.2.8

- Bölüm tablosunda yalnız medya dosyasıyla eklenmiş bölümler gösterilir; TMDB kayıtları sadece ekleme önerisidir.
- Bölüm eklerken TMDB önerisi ve eşitlenmiş medya kütüphanesinden video dosyası seçilir.
- Dosya boyutu, çözünürlük, video/ses bitrate’i, codec, uzantı ve süre ffprobe ile kaydedilir.
- Bölüm dosyası film sayfasından ayrılır; listeden kaldırma kaynak video dosyasını silmez.

## v1.2.7

- Sezon kartına tıklayınca TMDB’den o sezona ait bölümler açılır.
- Bölümler responsive tabloda TMDB kimliği, kapak görseli, kodu, yayın tarihi, süresi ve açıklamasıyla listelenir.
- Sezon detayında TMDB API hataları ve boş sezonlar için açıklayıcı durum gösterilir.

## v1.2.6

- Dizi detay sayfasındaki üst silme düğmesi kaldırıldı; dizi kategori listesindeki silme işlemi korunuyor.

## v1.2.5

- Dizi kategori sayfasındaki her dizinin yanına onaylı silme düğmesi eklendi.
- Dizi detayındaki sezon listesine sezon silme düğmesi eklendi.

## v1.2.4

- Dizi detay sayfasından dizinin kategorisi değiştirilebilir veya dizi silinebilir.
- Dizi silindiğinde o diziye bağlı sezon kayıtları da kaldırılır; diğer diziler korunur.
- Silme işlemi onay penceresiyle korunur.

## v1.2.3

- Dizi kategori sayfasına görünür **Dizi ekle** düğmesi eklendi.
- Dizi adı yazarken TMDB önerileri listelenir; seçilen dizi düğmesiyle kayıt yapılır.
- TMDB’de bulunan sezonlar dizi eklenirken otomatik alınır.

## v1.2.2

- Dizi detay sayfasından sezonlar elle oluşturulabilir.
- Sezon adı, numarası, bölüm sayısı, yayın tarihi ve açıklaması kaydedilebilir.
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
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.4.0.tar.gz -o SeloVideoManager-v1.4.0.tar.gz
tar -xzf SeloVideoManager-v1.4.0.tar.gz
cd SeloVideoManager-1.4.0
sudo bash install.sh
```

Kurulum `/opt/selovideomanager` altında uygulamayı, systemd servisini, Nginx'i ve HTTPS yardımcısını hazırlar. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## Mevcut sunucuyu güncelleme

Panelde **Güncellemeler** sayfasından v1.4.0 sürümünü yükleyin. Güncelleme mevcut uygulama veritabanını, `.env` dosyasını ve medya dosyalarını korur.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Gerçek `SECRET_KEY`, `.env` ve veritabanı dosyalarını GitHub'a eklemeyin.

