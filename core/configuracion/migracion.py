"""Tablas del motor de config (contrato: docs/contrato-panel-config.md).

Se aplica desde scripts/setup_app_db.py con el numero MIGRACION_MOTOR_CONFIG. Los numeros
100+ son de core: los forks numeran las suyas desde 6 y no chocan al hacer merge (un fork
que ya aplico su propia 6 se saltaria una 6 de core sin avisar).
"""

MIGRACION_MOTOR_CONFIG = 101

SQL_MOTOR_CONFIG = """
-- Una fila por version publicada: el documento COMPLETO (todas las secciones).
CREATE TABLE IF NOT EXISTS agent_motor_config_versiones (
    numero INTEGER PRIMARY KEY CHECK (numero > 0),
    secciones JSONB NOT NULL,
    huella TEXT NOT NULL,
    secciones_cambiadas TEXT[] NOT NULL DEFAULT '{}',
    nota TEXT,
    revierte_a INTEGER,
    publicada_por JSONB,
    publicada_en TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Un borrador por seccion. La fila no se borra al publicar ni al descartar: contenido
-- NULL significa "sin borrador" y revision sigue subiendo, asi un cliente con una
-- revision vieja siempre recibe 409.
CREATE TABLE IF NOT EXISTS agent_motor_config_borradores (
    seccion TEXT PRIMARY KEY,
    contenido JSONB,
    revision INTEGER NOT NULL DEFAULT 0,
    huella_base TEXT,
    guardado_por JSONB,
    guardado_en TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
