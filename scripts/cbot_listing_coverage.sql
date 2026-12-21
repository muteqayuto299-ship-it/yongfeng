-- CBOT listed outrights have no trade prices on zero-volume sessions.
ALTER TABLE public.daily_data
    ALTER COLUMN open DROP NOT NULL, ALTER COLUMN high DROP NOT NULL,
    ALTER COLUMN low DROP NOT NULL, ALTER COLUMN close DROP NOT NULL,
    DROP CONSTRAINT daily_data_contracts_vol_check,
    ADD CONSTRAINT daily_data_contracts_vol_check CHECK (
        (vol > 0 AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL)
        OR (vol = 0 AND open IS NULL AND high IS NULL AND low IS NULL AND close IS NULL)
    );
ALTER TABLE public.databento_daily_watermark ADD COLUMN IF NOT EXISTS listing_coverage jsonb;
COMMENT ON COLUMN public.databento_daily_watermark.listing_coverage IS '〔1〕按交易日核实的实际挂牌合约代码，用于自动补缺';