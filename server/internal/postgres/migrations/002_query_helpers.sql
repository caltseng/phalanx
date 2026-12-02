SET LOCAL search_path = phalanx, pg_catalog;

-- SQLite lower() is ASCII-only, including on strings containing decoded NUL.
CREATE FUNCTION ascii_lower(value bytea) RETURNS bytea
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog AS $$
DECLARE
    result bytea := value;
    i integer;
    ch integer;
BEGIN
    FOR i IN 0..octet_length(value)-1 LOOP
        ch := get_byte(value, i);
        IF ch BETWEEN 65 AND 90 THEN
            result := set_byte(result, i, ch + 32);
        END IF;
    END LOOP;
    RETURN result;
END $$;

REVOKE ALL ON FUNCTION ascii_lower(bytea) FROM PUBLIC;
