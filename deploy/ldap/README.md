# CA для LDAPS

Покладіть сюди `ca.crt` — кореневий (і за потреби проміжні) сертифікат AD CS у форматі PEM.
Ним перевіряються сертифікати контролерів домену при підключенні по LDAPS (порт 636).

Файл не потрапляє в git. У контейнері `app` доступний як `/etc/dbilling/ldap/ca.crt`
(шлях задається `DBL_LDAP_CA_FILE`).

Якщо є лише DER (`.cer`):

```sh
openssl x509 -inform der -in ca.cer -out ca.crt
```
