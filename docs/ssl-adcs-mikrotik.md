Створення Сертифікату в AD CS для Mikrotik

1. На сервері ADCS зайти в certlm
2. Certificates - local Computer -> Personal -> Certificates
3. All Tasks -> Request New Certificate -> Active Directory Enrollment Policy -> Web Server -> Configure Settings
   1. Вкладка Subject : 
   Type: Common name -> (full DN)
   Alt Name : DNS -> (full DN)
   2. Вкладка General :
   Friendly Name :  (full DN)
   3. Вкладка Private Key:
   Key Options -> Включити Make Private Key Exportable. Ok -> Enroll.
4. Після Enroll знаходимо свіжовиданий сертифікат в списку, All Tasks -> Export -> Yes, Export Private Key -> Знімаємо всі галочки -> Задати пароль -> Експортуємо в файл

Копіюємо сертифікат *.pfx на сервер Linux (або використовуємо openssl на windows) та розбираємо його на частини
openssl pkcs12 -in <server>.pfx -nocerts -nodes -out <server>.key
openssl pkcs12 -in <server>.pfx -clcerts -nokeys -out <server>.pem

Після чого копіюємо розібраний сертифікат на Mikrotik і встановлюємо його в Sysyem -> Certificates.
