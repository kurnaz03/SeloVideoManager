# SeloVideoManager

Flask tabanlı video yönetim paneli.

- **Sürüm:** `1.0.6`
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn ve Nginx
- **Panel portu:** TCP 8091

## v1.0.6

- Yönetim paneline GitHub kararlı sürümlerini denetleyen güncelleme sayfası eklendi.
- Yönetici, yeni sürümü panelden başlatabilir; işlem durumu ekranda gösterilir.
- Güncelleyici arşiv yollarını doğrular, dosya türlerini sınırlar ve başarısızlıkta önceki uygulama dosyalarını geri yükler.
- Güncelleme `.env`, veritabanı ve veri dizinine dokunmaz.
- Debian servis hesabının yazma izni olan dizin güncelleme geçici dosyaları için kullanılır.
- Paneldeki açıklama metni sürüm numarasını dinamik gösterir.
- Panel, servis yeniden başladıktan sonra güncelleme durumunu tamamlandı olarak toparlar.
- İndirme, kurulum ve yeniden başlatma aşamaları sayfa yenilenmeden anlık gösterilir.
- Yeni sürüm açıldığında güncelleme ekranı otomatik yenilenir.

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

## GitHub üzerinden ilk kurulum

Depo herkese açıktır. Debian sunucusunda:

```bash
sudo apt update
sudo apt install -y ca-certificates curl tar
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.0.6.tar.gz -o SeloVideoManager-v1.0.6.tar.gz
tar -xzf SeloVideoManager-v1.0.6.tar.gz
cd SeloVideoManager-1.0.6
sudo bash install.sh
```

Kurulum uygulamayı `/opt/selovideomanager` altına kopyalar, `selovideomanager` systemd servisini oluşturur ve Nginx'i 8091 portunda yapılandırır. İlk yönetici hesabını `http://SUNUCU_IP:8091/setup` adresinden oluşturun.

## v1.0.5 veya önceki sürümden bir defalık yükseltme

Mevcut sunucuda Nginx zaten 8091 portunu kullandığı için kurulum betiğini tekrar çalıştırmayın. İlk panel güncelleme desteğini kurmak için uygulama dizinini yenileyip servisi yeniden başlatın. Bu işlem `.env` ve `/var/lib/selovideomanager` verilerini korur:

```bash
cd /tmp
curl -fL https://github.com/kurnaz03/SeloVideoManager/archive/refs/tags/v1.0.6.tar.gz -o SeloVideoManager-v1.0.6.tar.gz
tar -xzf SeloVideoManager-v1.0.6.tar.gz
cd SeloVideoManager-1.0.6
sudo rsync -a --delete selovideomanager/ /opt/selovideomanager/selovideomanager/
sudo install -o selovideomanager -g selovideomanager -m 640 requirements.txt /opt/selovideomanager/requirements.txt
sudo install -o selovideomanager -g selovideomanager -m 640 VERSION /opt/selovideomanager/VERSION
sudo install -o selovideomanager -g selovideomanager -m 640 wsgi.py /opt/selovideomanager/wsgi.py
sudo chown -R selovideomanager:selovideomanager /opt/selovideomanager/selovideomanager
sudo /opt/selovideomanager/.venv/bin/pip install -r /opt/selovideomanager/requirements.txt
sudo systemctl restart selovideomanager
```

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

Yönetici panelini internete açmadan önce alan adı, HTTPS ve güvenlik duvarı erişimini yapılandırın. Gerçek `SECRET_KEY` değerlerini GitHub'a eklemeyin.
