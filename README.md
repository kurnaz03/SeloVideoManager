# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.0.2`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn ve Nginx
- **Panel portu:** TCP 8091

## v1.0.2

- Yönetim paneline GitHub kararlı sürümlerini denetleyen güncelleme sayfası eklendi.
- Yönetici, yeni sürümü panelden başlatabilir; işlem durumu ekranda gösterilir.
- Güncelleyici arşiv yollarını doğrular, dosya türlerini sınırlar ve başarısızlıkta önceki uygulama dosyalarını geri yükler.
- Güncelleme `.env`, veritabanı ve veri dizinine dokunmaz.

## v1.0.1

- Türkçe metinlerdeki karakter bozulmaları düzeltildi.
- Kurulum betiğinin satır sonları Linux ile uyumlu hale getirildi.
- Panel sürüm bilgisini dinamik gösterir.

## v1.0.0 kapsamı

- İlk açılışta yönetici hesabı oluşturma
- En az 12 karakterli parola ve CSRF koruması
- Oturum açma, kapatma ve oturum korumalı başlangıç paneli
- Sağlık kontrolü: `/health`
- Debian 12/13 için systemd ve Nginx yapılandırması

Film, dizi, indirme, dönüştürme ve canlı yayın modülleri sonraki geliştirme adımlarında eklenecektir.

## GitHub üzerinden ilk kurulum veya yükseltme

Depo herkese açıktır. Debian sunucusunda:

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.0.2.tar.gz -o SeloVideoManager-v1.0.2.tar.gz
tar -xzf SeloVideoManager-v1.0.2.tar.gz
cd SeloVideoManager-1.0.2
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

Yönetici panelini internete açmadan önce alan adı, HTTPS ve güvenlik duvarı erişimini yapılandırın. Gerçek `SECRET_KEY` değerlerini GitHub'a eklemeyin.
