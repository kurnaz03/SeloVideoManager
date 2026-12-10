# SeloVideoManager

Flask ile geliştirilen video yönetim panelinin başlangıç sürümü.

- **Sürüm:** `1.0.0` (`VERSION`)
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn ve Nginx
- **Kurulum:** `install.sh`

## v1.0.0 kapsamı

Bu ilk sürüm kurulum ve yönetici hesabı temelini sağlar:

- İlk açılışta güvenli yönetici hesabı oluşturma
- En az 12 karakterli parola ve CSRF koruması
- Oturum açma, oturum kapatma ve oturum korumalı başlangıç paneli
- Sağlık kontrolü: `/health`
- Debian 12/13 için systemd + Nginx kurulumu

Film, dizi, indirme, dönüştürme ve canlı yayın modülleri sonraki sürümlerde bu temel üzerine eklenecektir.

## GitHub üzerinden kurulum

Bu depo private olduğundan sunucudan klonlamak için GitHub'a salt okunur bir Deploy Key ekleyin. Sunucuda:

```bash
sudo apt update
sudo apt install -y git
ssh-keygen -t ed25519 -C "selovideomanager-server" -f ~/.ssh/id_ed25519
cat ~/.ssh/id_ed25519.pub
```

GitHub deposunda **Settings → Deploy keys → Add deploy key** bölümüne yalnızca `.pub` anahtarını ekleyin. **Allow write access** kapalı kalsın. Sonra sunucuda:

```bash
ssh -T git@github.com
git clone git@github.com:kurnaz03/SeloVideoManager.git /tmp/selovideomanager
cd /tmp/selovideomanager
sudo bash install.sh
```

Kurulum Debian sürümünü doğrular, gerekli paketleri yükler, uygulamayı `/opt/selovideomanager` altına kopyalar ve `selovideomanager` systemd servisini oluşturur. Web arayüzü Nginx üzerinden `8091` portunda açılır. İlk yönetici hesabı için:

```text
http://SUNUCU_IP:8091/setup
```

Sunucu güvenlik duvarında TCP `8091` portuna erişim açık olmalıdır. Yönetici girişini internete açmadan önce alan adı ve HTTPS yapılandırın.

## Servis komutları

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

## Geliştirme

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SECRET_KEY="yerel-gelistirme-icin-uzun-rastgele-bir-deger"
export DATABASE_PATH="$PWD/instance/app.db"
flask --app wsgi:app run --debug
```

Üretimde `SECRET_KEY` kurulum betiği tarafından rastgele oluşturulur. Gerçek anahtarları GitHub'a yüklemeyin.
