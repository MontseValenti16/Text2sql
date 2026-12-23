# Ablaciones: qué aporta cada fase

## Objetivo

Medir cuánto aporta cada fase de las herramientas con varias etapas. Para eso se quita **una
fase a la vez** y se vuelve a medir en las mismas condiciones que la herramienta completa:

- las mismas 80 consultas;
- el mismo modelo (Groq `openai/gpt-oss-120b`) y la misma temperatura de cada herramienta;
- las mismas rondas;
- la misma calificación (`recalificar.py`, en los tres modos).

Lo único que cambia es la fase quitada.

Vanna y opencode no tienen ablaciones, porque hacen una sola llamada al modelo y no tienen
fases que quitar.

## Reglas

1. **Se quita una sola fase.** El resto de la herramienta, sus prompts y su flujo quedan
   exactamente igual.
2. **El código original no se modifica.** La fase se quita desde el script de prueba
   (`probar_*.py --sin <fase>`). Cuando la herramienta trae su propio interruptor de
   ablación, se usa ese.
3. **Los resultados van aparte.** Cada variante tiene sus propios archivos,
   `resultados/herramientas/<herramienta>_sin_<fase>.csv` y `..._ejecuciones.csv`. Los
   resultados de la herramienta completa no se tocan.
4. **Cada ablación se verifica antes de gastar tokens.** `herramientas/verificar_ablaciones.py`
   usa un LLM falso y comprueba qué etapas llaman al modelo en cada variante.

## Variantes

### MAC-SQL (agentes Selector, Decomposer y Refiner)

| Variante | Fase quitada | Cómo se quita | Qué queda igual |
|---|---|---|---|
| `--sin selector` | Enlace de esquema (poda) | `ChatManager(without_selector=True)`, el interruptor que trae MAC-SQL para su ablación | El Decomposer recibe el esquema completo, con descripciones y valores de ejemplo, igual que cuando la base es pequeña y no se poda. El Refiner sigue igual. |
| `--sin decomposer` | Descomposición en subpreguntas (CoT) | El Decomposer usa `zeroshot_template` en lugar de su prompt de subpreguntas. Es el bloque "## Without decompose" que MAC-SQL deja comentado en `Decomposer.talk`. | Las mismas entradas (pregunta, evidencia y esquema podado), el mismo análisis del SQL y el mismo Refiner. |
| `--sin refiner` | Validación y corrección | `Refiner._is_need_refine` siempre devuelve `False`, como la línea comentada `# is_need = False` de `Refiner.talk`. | La consulta se sigue ejecutando una vez, pero nunca se corrige. El Selector y el Decomposer siguen igual. |

Hay que tener en cuenta que el Selector solo poda bases grandes: más de 6 columnas por tabla
en promedio o más de 30 en total. En las bases pequeñas de Spider ya no podaba, así que ahí
la variante sin Selector debería dar lo mismo que la completa.

### DIN-SQL (enlace de esquema, clasificación, generación y autocorrección)

| Variante | Fase quitada | Cómo se quita | Qué queda igual |
|---|---|---|---|
| `--sin enlace` | Enlace de esquema | No se llama al LLM para esta etapa. Las siguientes reciben `Schema_links: []`, que es lo mismo que usa el código original cuando no puede leer la respuesta de esa etapa. | La clasificación, la generación y la autocorrección, con sus mismos prompts. |
| `--sin clasificacion` | Clasificación de la dificultad | No se clasifica: todas las consultas usan el prompt de NON-NESTED, el intermedio. | El enlace de esquema y la autocorrección. |
| `--sin autocorreccion` | Autocorrección | No se llama al prompt `debuger`. La consulta final es la de la etapa de generación, recortada y limpiada igual que la respuesta de la autocorrección. | El enlace, la clasificación y la generación. |

**Decisión que hay que confirmar:** para quitar la clasificación hay que elegir un solo
prompt para todas las consultas. Se eligió NON-NESTED por dos razones:

- el prompt de NESTED necesita las subpreguntas que da la clasificación;
- el de EASY no tiene la representación intermedia.

### WrenAI (agente con capa semántica: wren_list_models, wren_dry_plan y wren_query)

| Variante | Fase quitada | Cómo se quita | Qué queda igual |
|---|---|---|---|
| `--sin dry_plan` | Validar y planear el SQL antes de ejecutarlo | El agente no recibe la herramienta `wren_dry_plan`. El system prompt de WrenToolkit se arma a partir de la lista de herramientas, así que el paso de dry_plan también desaparece del prompt. | `wren_list_models`, `wren_query` (que sigue permitiendo corregir a partir de los errores), el MDL y el límite de 25 pasos. |
| `--sin relaciones` | Relaciones entre tablas del MDL (las llaves foráneas que da la capa semántica) | El MDL se genera sin `relationships` y se guarda en otro proyecto (`data/wren/sin_relaciones/...`), que usa la misma copia DuckDB. | Las mismas tablas, columnas, tipos y llaves primarias. Un JOIN explícito se sigue ejecutando igual. |

Para calificar `wrenai_sin_relaciones`, `recalificar.py` ejecuta el SQL con el MDL sin
relaciones, igual que en la prueba.

## Relación con las fases del estudio (sección 17 del documento de resultados)

| Fase del estudio | MAC-SQL | DIN-SQL | WrenAI |
|---|---|---|---|
| 2/3. Preparación y enlace de esquema | sin Selector | sin enlace de esquema | sin relaciones |
| 5. Generación de SQL | sin Decomposer | sin clasificación | — |
| 6. Validación y corrección | sin Refiner | sin autocorrección | sin dry plan |

## Cómo correrlo

1. Verificar sin gastar tokens:
   ```bash
   python herramientas/verificar_ablaciones.py
   ```
   Tiene que terminar con "Todo bien".

2. Correr cada variante por rondas, igual que las herramientas completas. Por ejemplo, la
   ronda 1:
   ```bash
   python herramientas/probar_macsql.py --sin selector --ronda 1
   python herramientas/probar_macsql.py --sin decomposer --ronda 1
   python herramientas/probar_macsql.py --sin refiner --ronda 1
   python herramientas/probar_dinsql.py --sin enlace --ronda 1
   python herramientas/probar_dinsql.py --sin clasificacion --ronda 1
   python herramientas/probar_dinsql.py --sin autocorreccion --ronda 1
   python herramientas/probar_wrenai.py --sin dry_plan --ronda 1
   python herramientas/probar_wrenai.py --sin relaciones --ronda 1
   ```
   Después, `--ronda 2`, `--ronda 3` y `--ronda 4`.

3. Calificar y calcular las estadísticas:
   ```bash
   python herramientas/recalificar.py
   python herramientas/estadisticas.py
   ```
   `estadisticas.py` agrega `estadisticas_ablaciones.csv` (con costo, llamadas y tiempo de
   cada variante), la gráfica `graficas/ablaciones_modo_bird.png` con todas las variantes y
   una gráfica por herramienta, `graficas/ablaciones_<herramienta>.png`, con los aciertos
   totales, los aciertos por grupo y el costo de la herramienta completa y de cada variante. Cada variante se compara con su herramienta completa:
   - el promedio y la desviación estándar de cada una;
   - la diferencia;
   - en cuántas consultas pierde y en cuántas gana;
   - las mismas pruebas que entre herramientas (Welch sobre rondas, y t pareada y Wilcoxon
     sobre consultas), con corrección de Holm.

## Costo estimado

Es el costo de la ronda 4 de cada herramienta completa multiplicado por el número de
variantes y de rondas. Quitar una fase normalmente lo baja un poco.

| Herramienta | Por ronda | Variantes | 4 rondas |
|---|---|---|---|
| MAC-SQL | ~0.17 USD | 3 | ~2 USD |
| DIN-SQL | ~0.37 USD | 3 | ~4.4 USD |
| WrenAI | ~0.42 USD | 2 | ~3.4 USD |
| **Total** | | 8 | **~10 USD** |
