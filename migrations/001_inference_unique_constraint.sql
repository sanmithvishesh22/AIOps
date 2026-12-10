-- Migration: Add the inference idempotency key.
-- TimescaleDB 2.17.2 supports unique constraints on hypertables when the partition
-- column (ts) is included in the constraint.
--
-- The constraint creates its own unique index. This migration is repeatable and
-- refuses duplicate data or a same-named constraint with a different definition.
DO $migration$
DECLARE
    existing_definition TEXT;
    existing_valid BOOLEAN;
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'inference'::regclass
          AND conname = 'inference_unique'
    ) THEN
        SELECT pg_get_constraintdef(oid), convalidated
          INTO existing_definition, existing_valid
          FROM pg_constraint
         WHERE conrelid = 'inference'::regclass
           AND conname = 'inference_unique';
        IF existing_definition <> 'UNIQUE (ts, module, service, kind)'
           OR existing_valid IS DISTINCT FROM TRUE THEN
            RAISE EXCEPTION
                'inference_unique exists but is not the validated expected unique key';
        END IF;
        RETURN;
    END IF;

    IF EXISTS (
        SELECT 1
          FROM inference
         GROUP BY ts, module, service, kind
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION
            'duplicate inference keys exist; refusing to add inference_unique';
    END IF;

    ALTER TABLE inference ADD CONSTRAINT inference_unique
        UNIQUE (ts, module, service, kind);
END
$migration$;
