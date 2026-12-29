# Ms Zigzag Most — BIST Tarama Sistemi

Borsa İstanbul hisselerini iki tarama profiliyle değerlendiren, sonuçları tek HTML raporunda birleştiren ve sinyal performansını `Sonuçlar.html` panelinde gösteren araç seti.

Bu klasör GitHub deposunun kökü olacak şekilde hazırlanmıştır. `Veri/` önbelleği ve `Loglar/` repoya eklenmez; üretilen HTML raporları (`Sonuçlar.html`, `index.html`, `*_tarama.html`, `Taramalar/`) iş akışı tarafından repoya commit edilir.

GitHub Pages panel adresi: <https://fkcengizhan-crypto.github.io/mszigzagmostarama/>

## Tarama profilleri

| Profil | Motor | Zaman dilimleri |
|---|---|---|
| Tarama 1 | Klasik ZigZag %4 + MOST EMA(8, %1.5) | 1d + 1h |
| Tarama 2 | ZZBG (1d: D9/Dev60/B9, 1h: D27/Dev135/B4) + MOST EMA(8, %1.5) | 1d + 1h |

Varsayılan davranış: hem `1d` hem `1h` taranır. Sadece günlük tarama için `--skip-1h` kullanılır.

## Dosyalar

| Yol | Açıklama |
|---|---|
| `Tarama.py` | Birleşik tarayıcı; iki profili 1d + 1h olarak değerlendirir, kökte `YYYYMMDD_HHMM_tarama.html` üretir. |
| `Sonuc.py` | Kök ve `Taramalar/` altındaki raporları okur, sinyalleri güncel veriyle değerlendirir, `Sonuçlar.html` üretir. |
| `TaramaZamanli.py` | BIST gün durumunu kontrol eder; açıksa sırasıyla `Tarama.py --no-open` ve `Sonuc.py --no-open` çalıştırır, `Loglar/` altına log yazar. |
| `.github/workflows/tarama-sonuc.yml` | GitHub Actions iş akışı. `workflow_dispatch` ile tetiklenir; tarama ve sonuç adımlarını sırayla çalıştırır. |
| `index.html` | `Sonuçlar.html` kopyası; GitHub Pages kök adresi bu dosyayı açar. Her raporda otomatik güncellenir. |
| `.nojekyll` | GitHub Pages'in dosyaları Jekyll işlemeden olduğu gibi sunmasını sağlar. |
| `requirements.txt` | Python bağımlılıkları. |
| `.gitignore` | `Veri/` ve `Loglar/` dışarıda tutar; HTML raporları repoda izlenir. |

## Yerel test

```powershell
python -m pip install -r requirements.txt

# Kararı gör, tarama yapma
python TaramaZamanli.py --dry-run --force

# Günlük + saatlik tarama, tarayıcı açmadan
python Tarama.py --no-open

# Sonuç paneli, tarayıcı açmadan
python Sonuc.py --no-open
```

## GitHub tarafı

1. Bu klasörün içeriğini deponun köküne yükleyin. `.github` gizli klasör olduğu için web arayüzünde görünmeyebilir; görünür yapın veya `git push` kullanın.
2. Varsayılan dalın adı `main` olsun (farklıysa Apps Script `REF` özelliğini ona göre ayarlayın).
3. Depoda Actions etkin olsun.
4. Actions sekmesinde **BIST Tarama ve Sonuc** iş akışını açıp **Run workflow** ile elle test edebilirsiniz.
   - `force` işaretlenmezse BIST hafta sonu/resmi tatil/yarım gün kontrolü uygulanır.
   - `force` işaretlenirse bu kontrol atlanır; yalnızca test için kullanın.

### İş akışı sırası

1. Depo çekilir, Python 3.12 ve bağımlılıklar kurulur.
2. `Veri/` önbelleği geri yüklenir.
3. `python TaramaZamanli.py` çalışır:
   - BIST kapalıysa 0 ile çıkar, tarama yapılmaz.
   - Açıksa önce `Tarama.py --no-open`, başarılıysa `Sonuc.py --no-open` çalışır.
   - `Tarama.py` başarısız olursa `Sonuc.py` çalıştırılmaz ve iş akışı başarısız olur.
4. Güncel rapor `Taramalar/` arşivine kopyalanır.
5. `Sonuçlar.html` dosyası `index.html` olarak kopyalanır; `Sonuçlar.html`, kökteki güncel rapor ve `Taramalar/` arşivi repoya commit edilip `main` dalına push edilir.
6. GitHub Pages `main` dalı kökünden yayını otomatik günceller.
7. `Sonuçlar.html`, güncel `*_tarama.html` ve `Loglar/*.log` ayrıca artifact olarak yüklenir.
8. Özet, Actions çalıştırma özetine yazılır.

Rapor commit'i:
- `Sonuçlar.html` her çalıştırmada aynı dosyanın üzerine yazılır; repoda tek dosya olarak kalır.
- Her yeni tarama raporu kökte güncel `YYYYMMDD_HHMM_tarama.html` olarak durur; önceki kök rapor `Taramalar/` altına taşınır.
- Raporlar repoda biriktikçe repo büyür; eski `Taramalar/` dosyaları silinip commit edilirse çalışma ağacı temizlenir, ancak Git geçmişindeki eski kayıtlar kalır. Gerçek küçültme için geçmişin yeniden yazılması veya yeni bir repo gerekir.
- Commit ve push için workflow `contents: write` iznini kullanır. Depo ayarlarında Actions yazma izni kısıtlıysa **Settings → Actions → General → Workflow permissions** bölümünden **Read and write permissions** seçilmelidir.

Artifact adı: `bist-sonuclar-<çalıştırma_no>`; saklama süresi 30 gündür.

### GitHub Pages

Depo ayarlarında **Settings → Pages → Build and deployment** bölümünde kaynak `Deploy from a branch`, dal `main`, klasör `/ (root)` olarak seçilidir. `index.html` her raporda `Sonuçlar.html` ile güncellendiği için panel şu adreste açılır:

<https://fkcengizhan-crypto.github.io/mszigzagmostarama/>

- Kök adres `index.html` dosyasını açar.
- `Sonuçlar.html` dosyasına doğrudan erişim de korunur.
- Pages yayını repoya her push olduğunda birkaç dakika içinde güncellenir.
- Public depolarda Pages sitesi herkese açıktır.

Notlar:
- İlk çalıştırmada veri önbelleği olmadığı için tam geçmiş indirilir; sonraki çalıştırmalar `Veri/` önbelleğini kullanır.
- Public depolarda Actions ücretsizdir. Private depolarda aylık ücretsiz dakika sınırı vardır; Ubuntu runner 1x katsayıyla hesaplanır.
- `TaramaZamanli.py` içindeki BIST tatil takvimi 2026–2027 yıllarını kapsar. Sonraki yıllar için `BIST_CLOSED` / `BIST_HALF_DAYS` listeleri güncellenmelidir.

## Google Apps Script tetikleyicisi

Amaç: script.google.com üzerindeki ücretsiz zaman tetikleyicisiyle GitHub Actions `workflow_dispatch` çağırmak. Böylece ayrıca GitHub `schedule` cron'u kullanılmaz ve çift tetikleme oluşmaz.

> Not: Tetikleyici Apps Script tarafında ayrı yönetilir; bu depoda tetikleyici kaynak dosyası yer almaz.

### 1. Apps Script projesi

Tetikleyici ayrı bir Apps Script projesinde yönetilir. Proje Ayarları'ndan saat dilimini `Europe/Istanbul` yapın (önerilir; tetikleme saatini yaklaşık `:30` civarına getirir).

### 2. Tetikleyici ayarları

Tetikleyici kodunun başındaki `AYARLAR` bloğu doldurulur:

| Alan | Değer |
|---|---|
| `GITHUB_TOKEN` | GitHub Personal Access Token |
| `OWNER` | `fkcengizhan-crypto` |
| `REPO` | `mszigzagmostarama` |
| `WORKFLOW` | `tarama-sonuc.yml` |
| `REF` | `main` |

Token önerileri:
- **Fine-grained token:** yalnızca ilgili depoya erişim; `Actions: Read and write`, `Contents: Read-only`.
- **Classic token:** `repo` ve `workflow` kapsamları.

Token doğrudan Apps Script projesindeki koda yazılır; repoya eklenmez. Bu dosya public depoya yüklenmemelidir.

### 3. Tetikleyiciyi kurma

Ayrı yönetilen Apps Script projesinde `kurZamanlayici` fonksiyonunu bir kez çalıştırın ve izin isteğini onaylayın.

- Tek bir saatlik tetikleyici oluşturur (`zamanliTetik`).
- `zamanliTetik`, Europe/Istanbul saatine göre Pazartesi–Cuma 10:00–18:59 arasındaki saatlerde GitHub Actions çağrısı yapar.
- Aynı saat içinde ikinci kez tetiklemeyi `CacheService` ile engeller.
- BIST tatil ve yarım gün kararı Python tarafındaki `TaramaZamanli.py` tarafından verilir.

Kullanılabilir fonksiyonlar:

| Fonksiyon | İş |
|---|---|
| `kurZamanlayici()` | Saatlik tetikleyiciyi kurar/yeniler. |
| `kaldirZamanlayici()` | Saatlik tetikleyiciyi kaldırır. |
| `zamanliTetik()` | Zaman tetikleyicisinin çağırdığı fonksiyon. |
| `testEt()` | GitHub Actions'ı normal modda elle tetikler. |
| `testZorla()` | GitHub Actions'ı `force=true` ile tetikler. |

### 4. Doğrulama

1. Apps Script'te `testEt()` çalıştırın; günlükte `GitHub Actions tetiklendi` satırını görün.
2. GitHub deposunun **Actions** sekmesinde yeni bir `BIST Tarama ve Sonuc` çalıştırması açıldığını doğrulayın.
3. Başarılı çalıştırmada artifact içinde `Sonuçlar.html` ve güncel rapor dosyasını indirin.

Not: Ücretsiz Apps Script zaman tetikleyicileri dakika bazında garanti vermez; çalışma saati birkaç dakika kayabilir. Bu nedenle asıl BIST gün/saat kontrolü her zaman `TaramaZamanli.py` içinde yapılır.

## Kısıtlar ve güvenlik

- İş akışı yalnızca `workflow_dispatch` ile tetiklenir; kendi başına cron ile çalışmaz.
- `concurrency` grubu aynı anda ikinci taramanın başlamasını engeller.
- `GITHUB_TOKEN` repoya eklenmez; yalnızca Apps Script kodundaki `AYARLAR` bloğunda tutulur.
- `Veri/` ve `Loglar/` `.gitignore` kapsamındadır; üretilen HTML raporları repoya commit edilir.
- Yatırım tavsiyesi değildir; veriler yfinance üzerinden alınır.
