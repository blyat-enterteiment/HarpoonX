# Matriz de investigación para TMF y SPXS

La capa utiliza la señal diaria y el libro financiado de este paquete. Compara configuraciones de Kaufman específicas para cada ETF con MACD 12/30/9, RSI ascendente y salidas a 15 y 20 días naturales. Cada política empieza con USD 20,000 y mantiene su saldo entre bloques. El Core limita la asignación al admitir a un sexto por ETF y un tercio en conjunto.

## Ejecutar y reanudar

El panel CSV lleva las columnas `date,symbol,open,close,split,dividend`, una observación por sesión y ETF, precios de apertura y cierre por acción contemporánea, razón de desdoblamiento y distribución en fecha ex. Se requieren más de 240 sesiones comunes. Los límites de fecha deben coincidir con el periodo de desarrollo autorizado.

```bash
python -m quant.etf_mnp.random_matrix panel.csv resultados \
  --config quant/etf_mnp/random_matrix.json \
  --from-date 2025-01-02 --through 2026-10-30 \
  --batch-id lote-001 --size 32
```

Repetir el mismo identificador y tamaño recupera el lote. Otro identificador añade hasta ese número de celdas nuevas por plazo. SQLite conserva los ensayos, la identidad del panel, el código, la configuración y las decisiones congeladas. Las transacciones son atómicas y el identificador evita duplicados por reintento. Cuando se agota una matriz se devuelve el último resultado. Un cambio en datos, código o configuración requiere un registro distinto para preservar los resultados anteriores.

El registro `matriz.sqlite` es el checkpoint. La carpeta de cada lote conserva `estado.json`, toda la matriz acumulada a esa fecha, dos matrices cuadradas y su clasificación. Las filas de las matrices cuadradas corresponden a TMF y las columnas a SPXS. Una celda en blanco sigue sin evaluar. Una ventana 0 significa aplicar la señal MACD/RSI sin filtro adicional. Una decisión de efectivo en un bloque suspende nuevas admisiones y permite que las posiciones anteriores cumplan su plazo.

Para refinar una malla, usar un nuevo directorio y una configuración que incluya todas las opciones de la malla anterior y tenga `validation_trials` igual a cero. En la primera llamada, añadir `--inherit ruta/al/registro/anterior/matriz.sqlite`. Se importan todas las puntuaciones terminales compatibles, incluidas las perdedoras, y se evalúan hasta `--size` celdas adicionales por plazo. El historial, el código de puntuación y el mínimo de operaciones han de coincidir. Las siguientes llamadas pueden omitir `--inherit`.

## Selección y contraste

Con seis ventanas y seis umbrales existen 37 opciones por ETF y 1,369 pares. Tras tres referencias iniciales, el muestreo aleatorio sin reemplazo alterna exploración global y búsqueda de combinaciones vecinas a la mejor observada en entrenamiento. La semilla y el prefijo del historial determinan la secuencia. Evaluar más celdas de entrenamiento no modifica las decisiones ya congeladas del mismo registro.

Cada celda simula costes de 20 y 40 pb por lado. Para cada coste se calcula el crecimiento logarítmico medio diario de toda la ventana de entrenamiento y la mediana de las medias de sus tres tramos consecutivos. La puntuación es el menor de los cuatro valores, en puntos básicos logarítmicos por sesión. Para competir con efectivo se requiere puntuación positiva y el mínimo de operaciones configurado en ambos escenarios. Los empates se dirimen por menor caída a 40 pb y luego por el identificador de celda. El máximo solo es exacto dentro de la malla, el historial y la función definidos cuando se completan todas las celdas. Una búsqueda parcial devuelve el mejor observado.

Con `validation_trials` positivo se congela una decisión por bloque histórico de 60 sesiones antes de medir su resultado. El selector usa únicamente información anterior al periodo de separación de 20 sesiones. La evaluación incluye efectivo, la estrategia sin filtro y la estrategia previa que filtra solo TMF. El coste de 40 pb se cobra sobre las mismas admisiones. Los lotes posteriores amplían exclusivamente la búsqueda en entrenamiento. Con `validation_trials` igual a cero se generan solo matrices de entrenamiento, sin reevaluar los bloques históricos. Una prueba prospectiva requiere fechas posteriores a la elección de la regla.

```bash
python -m unittest -v quant.etf_mnp.test_noise quant.etf_mnp.test_random_matrix
```
