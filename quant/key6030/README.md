# KEY 60/30 para Alpaca Paper
Desde la raíz del repositorio con Python 3.12, pandas 2.2.3, numpy 2.3.5.
Se requiere una cuenta paper dedicada, inicialmente en efectivo con al menos USD 20,000,
autorización SIP y un directorio persistente para el diario. El exceso inicial queda
fuera del presupuesto. Usar exclusivamente esta estrategia en la cuenta, sin transferencias.
Variables APCA_API_KEY_ID, APCA_API_SECRET_KEY y KEY6030_PAPER_ACCOUNT_ID.
Para una vista previa ejecutar en los primeros cinco minutos de la sesión regular:

    python -m quant.key6030.paper --journal /ruta/persistente/key.sqlite

Para activar la transmisión a la cuenta simulada añadir --submit-paper.
El proceso atiende una sola apertura y consulta los recibos cada dos segundos.
Para uso diario invocarlo a las 09:30 America/New_York en sesiones bursátiles.
Reintentar con el mismo diario. Un recibo parcial sigue pendiente hasta completarse.
Una orden rechazada, vencida o cancelada requiere revisión. Ante cambio de sesión
con órdenes pendientes el motor detiene el envío. Verificar los recibos del bróker.
El límite de 90% es un objetivo al dimensionar con valoraciones del bróker.
Deslizamiento y cambios de cotización pueden generar desviación entre recibos.

    python -m unittest -v quant.key6030.test_paper

Para reproducir la calibración, extraer HarpoonX_Destilacion.zip en una carpeta y ejecutar:

    python -m quant.key6030.calibrate_key /ruta/estudio

calibration.txt contiene lento, salida, adelanto entrada, adelanto salida, coste,
entradas TMF, saldo USD y caída máxima porcentual. La señal usa cierres de TMF
ajustados por splits desde 2025-01-02, RSI Wilder 14, filtro de eficiencia 26 >= 0.20
y giro de uno de dos histogramas MACD 12/30/9 (precio o RSI), con RSI ascendente.
Tras 60 sesiones de inicialización, cambia en la apertura posterior; vuelve a TMV
en la primera apertura al alcanzar 20 días naturales. El 30% se reparte entre
TQQQ, SPXL, HIBL y HCMT. Las variantes adelantadas solo intervienen en calibración.
