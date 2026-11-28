-- Four test users. Only bcrypt hashes are stored; the plain test passwords are listed in the README
-- (password pattern: <username>@Pep26). Re-running updates hashes/roles in place.
INSERT INTO users (username, full_name, password_hash, is_creator, is_approver) VALUES
    ('creator1', 'Creator One', '$2b$12$DckA9vD9L82NNHXFW9L4aO2DheHUNbImGKfajZFy3dcEzn9T6iB4.', TRUE, FALSE),
    ('creator2', 'Creator Two', '$2b$12$sQEghcNFMl45UH9NcHzozeFxv5cVTSzGwaCqxavPIBwYG2p4tRoyS', TRUE, FALSE),
    ('approver1', 'Approver One', '$2b$12$L4y2a4kP7LInaunZ4mt1KOC0SJwbke.o.s7IoESYIXs7WygT.fIqC', FALSE, TRUE),
    ('lead1', 'Lead One', '$2b$12$aQsUgwoHDF0PnzDs3c.ksuR.NZ.JvglzqsMOh2oW/Ejh6HLEZcG86', TRUE, TRUE)
ON CONFLICT (username) DO UPDATE
SET full_name = EXCLUDED.full_name, password_hash = EXCLUDED.password_hash,
    is_creator = EXCLUDED.is_creator, is_approver = EXCLUDED.is_approver;
