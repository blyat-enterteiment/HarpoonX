# HACI C31: reparación del loop en sombra

Exclusivamente I+D. No autoriza órdenes, promoción, cambios de tamaño, despliegue ni apertura de muestras reservadas. El optimizador original completa su llamada primero; los fallos de sombra se devuelven como SHADOW_BLOCKED y no reescriben su decisión. Use un SQLite distinto del original, mediante Journal. V2 no migra ni reutiliza estados v1.

## Etiquetas económicas y causalidad

1. Extraiga el ZIP privado HarpoonX_C26_Extension_SIP_2025_2026. No incluya la cinta, SQLite, coeficientes ajustados u observaciones derivadas en el repositorio.
2. Desde el checkout: PYTHONPATH=quant OPENBLAS_NUM_THREADS=1 python quant/examples/haci_c31_sip_replay.py --c26 /ruta/extraida --out /ruta/privada/nueva. Este comando crea dos flujos distintos por coste y sus manifiestos. Verifica hashes de barras, calendario, acciones y adaptador. Usa aperturas SIP, no fills. El manifiesto fija hashes del flujo, de cada etiqueta y de las fuentes, reloj de cierres y coeficientes iniciales. Obtener el pin de una copia confiable, no del panel en admisión. Hashes prueban correspondencia con el archivo, no certificación independiente del proveedor.
3. Para reproducir offline use quant.haciMeta con enabled, statePath, feedBundle, manifestPath y manifestSha256 y el reloj histórico ya existente. No combine flujo automático y panel manual. Use un archivo por cuenta/origen/coste, sin mutar un manifiesto usado. No es una configuración para la ejecución operativa.
4. Cada etiqueta conserva señal, fin, disponibilidad, identificador y huellas. Una tenencia de cinco sesiones termina seis aperturas después del cierre decisorio. La etiqueta sólo se vuelve disponible al cierre de ese día porque procede de barras diarias. Se atribuye al estado de origen mediante covarianza de rezago. El productor de prueba usa una única etiqueta por ventana sin traslape, con una prioridad ajena al predictor. La actualización simultánea supone R diagonal; no modela dependencia de otros productores.
5. Reintentos idénticos no se aplican; un identificador repetido con otros bytes se rechaza. Campañas distintas de la misma hora se procesan juntas, con orden canónico. La última hora puede completarse sin reescribir decisiones históricas ya emitidas. Un evento nuevo anterior a ese reloj requiere reconstrucción offline con un archivo íntegro.

## Modelo y evaluación

El posterior de sombra recibe etiquetas maduras. STABLE y WATCH congelan los coeficientes publicados. ADAPT requiere dos grupos de madurez distintos con sorpresas concordantes dentro del plazo; la propagación Q es por sesión. Son parámetros de ingeniería, no una calibración económica.

El replay arranca con Ridge estimado con campañas maduras de 2022–2024. Coeficientes fijos, actualización continua, selectiva y C26 conservan reloj, costes y exposición; sólo cambia qué activo se escoge. El tramo 2025–octubre 2026 ya se usó en el proyecto; no es validación prospectiva. Falta BBO completo y un tramo independiente. El sellado a partir de noviembre de 2026 se conserva.
