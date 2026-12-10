# SeloVideoManager

Flask ile geli�tirilen video y�netim panelinin ba�lang�� s�r�m�.

- **S�r�m:** `1.0.0` (`VERSION`)
- **Desteklenen sistemler:** Debian 12 ve Debian 13
- **Teknoloji:** Python, Flask, SQLite, Gunicorn ve Nginx
- **Kurulum:** `install.sh`

## v1.0.0 kapsam�

Bu ilk s�r�m kurulum ve y�netici hesab� temelini sa�lar:

- �lk a��l��ta g�venli y�netici hesab� olu�turma
- En az 12 karakterli parola ve CSRF korumas�
- Oturum a�ma, oturum kapatma ve oturum korumal� ba�lang�� paneli
- Sa�l�k kontrol�: `/health`
- Debian 12/13 i�in systemd + Nginx kurulumu

Film, dizi, indirme, d�n��t�rme ve canl� yay�n mod�lleri sonraki s�r�mlerde bu temel �zerine eklenecektir.

## GitHub �zerinden kurulum

Bu depo private oldu�undan sunucudan klonlamak i�in GitHub'a salt okunur bir Deploy Key ekleyin. Sunucuda:

```bash
sudo apt update
sudo apt install -y git
ssh-keygen -t ed25519 -C "selovideomanager-server" -f ~/.ssh/id_ed25519
cat ~/.ssh/id_ed25519.pub
```

GitHub deposunda **Settings  Deploy keys  Add deploy key** b�l�m�ne yaln�zca `.pub` anahtar�n� ekleyin. **Allow write access** kapal� kals�n. Sonra sunucuda:

```bash
ssh -T git@github.com
git clone git@github.com:kurnaz03/SeloVideoManager.git /tmp/selovideomanager
cd /tmp/selovideomanager
sudo bash install.sh
```

Kurulum Debian s�r�m�n� do�rular, gerekli paketleri y�kler, uygulamay� `/opt/selovideomanager` alt�na kopyalar ve `selovideomanager` systemd servisini olu�turur. Web aray�z� Nginx �zerinden `8091` portunda a��l�r. �lk y�netici hesab� i�in:

```text
http://SUNUCU_IP:8091/setup
```

Sunucu g�venlik duvar�nda TCP `8091` portuna eri�im a��k olmal�d�r. Y�netici giri�ini internete a�madan �nce alan ad� ve HTTPS yap�land�r�n.

## Servis komutlar�

```bash
sudo systemctl status selovideomanager --no-pager
sudo systemctl restart selovideomanager
sudo journalctl -u selovideomanager -f
sudo nginx -t
```

## Geli�tirme

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SECRET_KEY="yerel-gelistirme-icin-uzun-rastgele-bir-deger"
export DATABASE_PATH="$PWD/instance/app.db"
flask --app wsgi:app run --debug
```

�retimde `SECRET_KEY` kurulum beti�i taraf�ndan rastgele olu�turulur. Ger�ek anahtarlar� GitHub'a y�klemeyin.

