WITH expertise_info AS ( 
	SELECT
		e.id AS expertise_id,
		e.subjectContract,
		u.id AS user_expertise_id,
		u.name AS expertise_name,
		CASE 
		    WHEN u.name IS NOT NULL AND TRIM(u.name) != '' 
		    THEN LOWER(SUBSTRING_INDEX(TRIM(u.name), ' ', 1))
		    ELSE ''
		END AS expertise_surname,
		CASE 
		    WHEN u.director IS NOT NULL AND TRIM(u.director) != '' 
		    THEN LOWER(SUBSTRING_INDEX(TRIM(u.director), ' ', 1))
		    ELSE ''
		END AS expertise_director,
		u.organization AS expertise_organization,
		u.director AS expertise_director_name,
		u.inn AS expertise_inn,
		u.kpp AS expertise_kpp,
		e.priceContract, 
		e.exucutorContract, 
		CASE e.examination
			WHEN 2 THEN 0
			ELSE e.examination
		END AS expertise_examination,
		CASE 
			WHEN e.`object` IN (1,7) THEN 'Результаты исполнения заключенных контрактов/договоров Минобрнауки России и подведомственных Минобрнауки России организаций на выполнение работ/оказание услуг/поставку товара'
			WHEN e.`object` IN (2) THEN 'Результаты исполнения заключенных Минобрнауки России и подведомственных Минобрнауки России организаций соглашений на предоставление субсидий в виде грантов (основная экспертиза и дополнительные проверки при необходимости)'
			WHEN e.`object` IN (3) THEN 'Проекты государственных заданий Минобрнауки России для подведомственных организаций (предварительная экспертиза)'
			WHEN e.`object` IN (4) THEN 'Результаты исполнения государственных заданий Минобрнауки России для подведомственных организаций'
			WHEN e.`object` IN (5,6) THEN 'Сведения и документы о закупочной деятельности подведомственных Минобрнауки России организаций'
		END AS expertise_direction,
		CASE e.checkType 
			WHEN 2 THEN 'Сведения и документы о закупочной деятельности организации (мониторинг закупок)'
		END AS expertise_monitoring,	
		CASE 
			WHEN e.`object` IN (1,7) THEN 'Результаты исполнения заключенных государственных контрактов/договоров'
			WHEN e.`object` IN (2) THEN 'Результаты исполнения соглашений на предоставление субсидий в виде грантов (основная экспертиза и дополнительные проверки при необходимости)'
			WHEN e.`object` IN (3) THEN 'Проекты государственных заданий (предварительная экспертиза)'
			WHEN e.`object` IN (4) THEN 'Результаты исполнения государственных заданий'
			WHEN e.`object` IN (5,6) THEN 'Закупочная деятельность'
		END AS experienceExpertise_direction,
		e.`type`,
		COALESCE(e.regionExpertise, 'Экспертиза отчетов') AS expertise_regionExpertise,
		REGEXP_REPLACE(
			CONCAT_WS(' ',
				LOWER(COALESCE(e.regionExpertise, 'контракт, договор')),
				LOWER(COALESCE(e.regionExpertise, 'контракт, договор')),
				"руководитель", "начальник",
				LOWER(e.subjectContract), 
				LOWER(e.directionContract), 
				LOWER(u.organization), 
				LOWER(u.okved_name)
			), '["''«»]', '') AS expertise_text_feature, 
		CASE 
			WHEN u.region_id IS NULL 
			THEN 
				CASE CAST(SUBSTRING(u.inn, 1, 2) AS UNSIGNED)
					WHEN 86 THEN 81
					WHEN 87 THEN 82
					WHEN 89 THEN 83
					WHEN 90 THEN 84
					WHEN 91 THEN 85
					WHEN 92 THEN 86
					WHEN 93 THEN 87
					WHEN 94 THEN 88
					WHEN 95 THEN 89
					WHEN 97 THEN 77
					ELSE CAST(SUBSTRING(u.inn, 1, 2) AS UNSIGNED)
				END
			ELSE u.region_id
		END AS expertise_region_id,
		e.declineExperts,
		e.requestExperts,
		(SELECT value FROM settings WHERE `key` IN ('max_experts_per_invite') LIMIT 1) AS max_experts_per_invite,
		GREATEST(
			(SELECT value FROM settings WHERE `key` IN ('max_newbies_per_invite') LIMIT 1)
			-
			(
				(
					SELECT COUNT(*)
					FROM users u1
					LEFT JOIN expertises e1 ON u1.id MEMBER OF(e1.experts)
					WHERE e1.id = ? AND u1.benefitExpertisesCount > 0
				)
				+
				(
					SELECT COUNT(*)
					FROM expertise_experts ee 
					LEFT JOIN users u ON u.id = ee.expert_id
					WHERE ee.expertise_id = ? 
					AND u.benefitExpertisesCount > 0 
				)
			), 0) AS max_newbies_per_invite
	FROM expertises e
	JOIN users u
	ON e.user_id = u.id
	WHERE e.id = ?
), expertise_with_coords AS (
	SELECT
		*,
		CASE expertise_region_id
			WHEN 1 THEN 44.6089
			WHEN 2 THEN 54.7355
			WHEN 3 THEN 51.8335
			WHEN 4 THEN 51.9581
			WHEN 5 THEN 42.9831
			WHEN 6 THEN 43.1667
			WHEN 7 THEN 43.4853
			WHEN 8 THEN 46.3080
			WHEN 9 THEN 44.2269
			WHEN 10 THEN 61.7850
			WHEN 11 THEN 61.6688
			WHEN 12 THEN 56.6344
			WHEN 13 THEN 54.1870
			WHEN 14 THEN 62.0278
			WHEN 15 THEN 43.0241
			WHEN 16 THEN 55.7963
			WHEN 17 THEN 51.7191
			WHEN 18 THEN 56.8527
			WHEN 19 THEN 53.7224
			WHEN 20 THEN 43.3180
			WHEN 21 THEN 56.1439
			WHEN 22 THEN 53.3561
			WHEN 23 THEN 45.0355
			WHEN 24 THEN 56.0153
			WHEN 25 THEN 43.1332
			WHEN 26 THEN 45.0445
			WHEN 27 THEN 48.4827
			WHEN 28 THEN 50.2907
			WHEN 29 THEN 64.5473
			WHEN 30 THEN 46.3476
			WHEN 31 THEN 50.5974
			WHEN 32 THEN 53.2434
			WHEN 33 THEN 56.1290
			WHEN 34 THEN 48.7071
			WHEN 35 THEN 59.2205
			WHEN 36 THEN 51.6615
			WHEN 37 THEN 57.0004
			WHEN 38 THEN 52.2864
			WHEN 39 THEN 54.7104
			WHEN 40 THEN 54.5140
			WHEN 41 THEN 53.0376
			WHEN 42 THEN 55.3547
			WHEN 43 THEN 58.6036
			WHEN 44 THEN 57.7677
			WHEN 45 THEN 55.4410
			WHEN 46 THEN 51.7304
			WHEN 47 THEN 59.9391
			WHEN 48 THEN 52.6088
			WHEN 49 THEN 59.5682
			WHEN 50 THEN 55.7558
			WHEN 51 THEN 68.9707
			WHEN 52 THEN 56.3269
			WHEN 53 THEN 58.5228
			WHEN 54 THEN 55.0084
			WHEN 55 THEN 54.9893
			WHEN 56 THEN 51.7682
			WHEN 57 THEN 52.9703
			WHEN 58 THEN 53.1951
			WHEN 59 THEN 58.0105
			WHEN 60 THEN 57.8194
			WHEN 61 THEN 47.2225
			WHEN 62 THEN 54.6293
			WHEN 63 THEN 53.1959
			WHEN 64 THEN 51.5336
			WHEN 65 THEN 46.9591
			WHEN 66 THEN 56.8380
			WHEN 67 THEN 54.7826
			WHEN 68 THEN 52.7213
			WHEN 69 THEN 56.8587
			WHEN 70 THEN 56.4846
			WHEN 71 THEN 54.1931
			WHEN 72 THEN 57.1530
			WHEN 73 THEN 54.3142
			WHEN 74 THEN 55.1600
			WHEN 75 THEN 52.0339
			WHEN 76 THEN 57.6261
			WHEN 77 THEN 55.7558
			WHEN 78 THEN 59.9391
			WHEN 79 THEN 48.7947
			WHEN 80 THEN 67.6381
			WHEN 81 THEN 61.0032
			WHEN 82 THEN 64.7364
			WHEN 83 THEN 66.5299
			WHEN 84 THEN 47.8388
			WHEN 85 THEN 44.9521
			WHEN 86 THEN 44.6167
			WHEN 87 THEN 48.0159
			WHEN 88 THEN 48.5740
			WHEN 89 THEN 46.6354
		END AS expertise_lon,
		CASE expertise_region_id
			WHEN 1 THEN 40.1005
			WHEN 2 THEN 55.9917
			WHEN 3 THEN 107.5841
			WHEN 4 THEN 85.9603
			WHEN 5 THEN 47.5047
			WHEN 6 THEN 44.8167
			WHEN 7 THEN 43.6071
			WHEN 8 THEN 44.2558
			WHEN 9 THEN 42.0465
			WHEN 10 THEN 34.3469
			WHEN 11 THEN 50.8365
			WHEN 12 THEN 47.8998
			WHEN 13 THEN 45.1839
			WHEN 14 THEN 129.7315
			WHEN 15 THEN 44.6905
			WHEN 16 THEN 49.1089
			WHEN 17 THEN 94.4378
			WHEN 18 THEN 53.2115
			WHEN 19 THEN 91.4437
			WHEN 20 THEN 45.6982
			WHEN 21 THEN 47.2489
			WHEN 22 THEN 83.7636
			WHEN 23 THEN 38.9753
			WHEN 24 THEN 92.8932
			WHEN 25 THEN 131.9113
			WHEN 26 THEN 41.9691
			WHEN 27 THEN 135.0839
			WHEN 28 THEN 127.5272
			WHEN 29 THEN 40.5668
			WHEN 30 THEN 48.0302
			WHEN 31 THEN 36.5889
			WHEN 32 THEN 34.3642
			WHEN 33 THEN 40.4066
			WHEN 34 THEN 44.5169
			WHEN 35 THEN 39.8915
			WHEN 36 THEN 39.2003
			WHEN 37 THEN 40.9739
			WHEN 38 THEN 104.2807
			WHEN 39 THEN 20.4522
			WHEN 40 THEN 36.2614
			WHEN 41 THEN 158.6510
			WHEN 42 THEN 86.0873
			WHEN 43 THEN 49.6680
			WHEN 44 THEN 40.9264
			WHEN 45 THEN 65.3411
			WHEN 46 THEN 36.1926
			WHEN 47 THEN 30.3159
			WHEN 48 THEN 39.5992
			WHEN 49 THEN 150.8085
			WHEN 50 THEN 37.6173
			WHEN 51 THEN 33.0750
			WHEN 52 THEN 44.0059
			WHEN 53 THEN 31.2699
			WHEN 54 THEN 82.9357
			WHEN 55 THEN 73.3682
			WHEN 56 THEN 55.0974
			WHEN 57 THEN 36.0635
			WHEN 58 THEN 45.0183
			WHEN 59 THEN 56.2342
			WHEN 60 THEN 28.3318
			WHEN 61 THEN 39.7187
			WHEN 62 THEN 39.7396
			WHEN 63 THEN 50.1002
			WHEN 64 THEN 46.0343
			WHEN 65 THEN 142.7380
			WHEN 66 THEN 60.5975
			WHEN 67 THEN 32.0453
			WHEN 68 THEN 41.4527
			WHEN 69 THEN 35.9176
			WHEN 70 THEN 84.9476
			WHEN 71 THEN 37.6173
			WHEN 72 THEN 65.5343
			WHEN 73 THEN 48.4031
			WHEN 74 THEN 61.4006
			WHEN 75 THEN 113.4996
			WHEN 76 THEN 39.8845
			WHEN 77 THEN 37.6173
			WHEN 78 THEN 30.3159
			WHEN 79 THEN 132.9218
			WHEN 80 THEN 53.0069
			WHEN 81 THEN 69.0189
			WHEN 82 THEN 177.4835
			WHEN 83 THEN 66.6145
			WHEN 84 THEN 35.1396
			WHEN 85 THEN 34.1024
			WHEN 86 THEN 33.5254
			WHEN 87 THEN 37.8029
			WHEN 88 THEN 39.3078
			WHEN 89 THEN 32.6169
		END AS expertise_lat	
	FROM expertise_info
), recent_declines AS (
    SELECT 
        CAST(jt.expert_id AS UNSIGNED) AS expert_id,
        STR_TO_DATE(JSON_UNQUOTE(JSON_EXTRACT(e.declineExperts, CONCAT('$."', jt.expert_id, '"'))), '%Y-%m-%d %H:%i:%s') AS decline_date,
        e.id AS expertise_id
    FROM expertises e,
    JSON_TABLE(
        JSON_KEYS(e.declineExperts),
        '$[*]' COLUMNS (
            expert_id VARCHAR(50) PATH '$'
        )
    ) AS jt
    WHERE e.declineExperts IS NOT NULL 
      AND JSON_LENGTH(e.declineExperts) > 0
      AND STR_TO_DATE(JSON_UNQUOTE(JSON_EXTRACT(e.declineExperts, CONCAT('$."', jt.expert_id, '"'))), '%Y-%m-%d %H:%i:%s') >= DATE_SUB(NOW(), INTERVAL 7 DAY)
),
expert_decline_counts AS (
    SELECT 
        expert_id,
        COUNT(*) AS decline_count,
        MAX(decline_date) AS last_decline_date
    FROM recent_declines rd
    WHERE NOT EXISTS (
        SELECT 1 FROM expertise_experts ee 
        WHERE ee.expertise_id = rd.expertise_id 
          AND ee.expert_id = rd.expert_id
    )
    GROUP BY expert_id
    HAVING COUNT(*) >= 2
),
declines_since_start AS (
    SELECT
        d.expert_id,
        COUNT(DISTINCT d.expertise_id) AS expert_declines
    FROM (
        SELECT
            CAST(jt.expert_id AS UNSIGNED) AS expert_id,
            e.id AS expertise_id
        FROM expertises e,
        JSON_TABLE(
            JSON_KEYS(e.declineExperts),
            '$[*]' COLUMNS (
                expert_id VARCHAR(50) PATH '$'
            )
        ) AS jt
        WHERE e.deleted_at IS NULL AND (e.status IS NULL OR e.status <> {{EXCLUDED_STATUS}})
          AND JSON_TYPE(e.declineExperts) = 'OBJECT'
          AND STR_TO_DATE(JSON_UNQUOTE(JSON_EXTRACT(e.declineExperts, CONCAT('$."', jt.expert_id, '"'))), '%Y-%m-%d %H:%i:%s') >= '{{RATING_START}}'
        UNION ALL
        SELECT
            jt.expert_id,
            e.id AS expertise_id
        FROM expertises e,
        JSON_TABLE(
            e.declineExperts,
            '$[*]' COLUMNS (
                expert_id INT PATH '$'
            )
        ) AS jt
        WHERE e.deleted_at IS NULL AND (e.status IS NULL OR e.status <> {{EXCLUDED_STATUS}})
          AND JSON_TYPE(e.declineExperts) = 'ARRAY'
          AND e.dateStatus2 >= '{{RATING_START}}'
    ) d
    WHERE d.expert_id IS NOT NULL
      AND NOT EXISTS (
        SELECT 1 FROM expertise_experts ee
        WHERE ee.expertise_id = d.expertise_id
          AND ee.expert_id = d.expert_id
    )
    GROUP BY d.expert_id
),
blocked_experts AS (
	SELECT expert_id
    FROM expert_decline_counts
    WHERE DATEDIFF(CURDATE(), DATE(last_decline_date)) < 3
), experts AS (
	SELECT 
		u.id AS expert_id,
		u.name AS expert_name,
		CASE 
		    WHEN u.name IS NOT NULL AND TRIM(u.name) != '' 
		    THEN LOWER(SUBSTRING_INDEX(TRIM(u.name), ' ', 1))
		    ELSE ''
		END AS expert_surname,
		u.organization AS expert_organization,
		u.diplom AS expert_diplom, 
		u.organization_inn AS expert_organization_inn,
		u.organization_kpp AS expert_organization_kpp,
		u.diplom_inn AS expert_diplom_inn,
		u.diplom_kpp AS expert_diplom_kpp,
		(CASE WHEN u.email IS NOT NULL THEN 1 ELSE 0 END 
			+ CASE WHEN u.contactEmail IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.organization IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.snils IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.passport IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.datePassport IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.code IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.birthday IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.phone IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.`number` IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.bank IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.bik IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.correspondentNumber IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.innOplata IS NOT NULL THEN 1 ELSE 0 END
			+ CASE WHEN u.kpp IS NOT NULL THEN 1 ELSE 0 END) / 15 AS personal_block, 
		u.directions,
		CASE 
			WHEN u.regionExpertises IS NULL THEN CAST('["Экспертиза отчетов"]' AS JSON)
			ELSE u.regionExpertises
		END AS expert_regionExpertises,
		REGEXP_REPLACE(
			CONCAT_WS(' ', 
				LOWER(u.`position`), 
				LOWER(u.organization), 
				LOWER(t.name), 
				LOWER(et.name), 
				LOWER(u.qualification), 
				LOWER(u.speciality), 
				LOWER(u.branchScienceDegree), 
				LOWER(u.branchScienceAcademicTitle),
				LOWER(u.diplom)
			), '["''«»]', '') AS expert_text_feature,
		u.examination AS expert_examination,		
		CASE 
			WHEN u.region_id IS NULL 
			THEN 
				CASE CAST(SUBSTRING(inn, 1, 2) AS UNSIGNED)
					WHEN 86 THEN 81
					WHEN 87 THEN 82
					WHEN 89 THEN 83
					WHEN 90 THEN 84
					WHEN 91 THEN 85
					WHEN 92 THEN 86
					WHEN 93 THEN 87
					WHEN 94 THEN 88
					WHEN 95 THEN 89
					WHEN 97 THEN 77
					ELSE CAST(SUBSTRING(inn, 1, 2) AS UNSIGNED)
				END
			ELSE u.region_id
		END AS expert_region_id, 
		u.education,
		u.experience,
		COALESCE((YEAR(CURDATE()) - u.yearDegree), 0) AS degreeExperience, 
		COALESCE((YEAR(CURDATE()) - u.yearAcademicTitle), 0) AS academicTitleExperience, 
		CASE 
			WHEN u.publication = 1 
				OR (JSON_LENGTH(u.linkPublication) > 0 
				AND CAST(u.linkPublication AS JSON) != CAST('[null]' AS JSON))
			THEN 1
			ELSE 0
		END AS publication,
		CASE 
			WHEN CAST(u.linkPublication AS JSON) = CAST('[null]' AS JSON) 
			THEN 0
			ELSE JSON_LENGTH(u.linkPublication)
		END AS countPublications,
		CASE 
			WHEN u.monographs = 1 
				OR (JSON_LENGTH(u.linkMonographs) > 0 
				AND CAST(u.linkMonographs AS JSON) != CAST('[null]' AS JSON))
			THEN 1
			ELSE 0
		END AS monographs,
		CASE 
			WHEN CAST(u.linkMonographs AS JSON) = CAST('[null]' AS JSON) 
			THEN 0
			ELSE JSON_LENGTH(u.linkMonographs)
		END AS countMonographs,
		u.experienceExpertise,
		u.benefitExpertisesCount,
		CASE WHEN u.benefitExpertisesCount > 0 
			AND COALESCE(u.workExpertise, (SELECT value FROM settings WHERE `key` IN ('max_applications_per_expert'))) > 0 
			THEN 1
			ELSE COALESCE(u.workExpertise, (SELECT value FROM settings WHERE `key` IN ('max_applications_per_expert')))
		END AS desiredWeekWorkload,
        COALESCE(
            (
                SELECT JSON_ARRAYAGG(
                    CASE 
                        WHEN ecp.expert_one_id = u.id THEN ecp.expert_two_id 
                        ELSE ecp.expert_one_id 
                    END
                )
                FROM expert_constraint_pairs ecp
                WHERE ecp.expert_one_id = u.id OR ecp.expert_two_id = u.id
            ), 
            CAST('[]' AS JSON)
        ) AS constraint_experts,
		COUNT(CASE WHEN ee.expertise_id IN (SELECT id FROM expertises WHERE status IN (4,5)) THEN 1 END) AS countExpertise,
		COUNT(CASE 
				WHEN ee.group_formed_at >= '{{RATING_START}}' 
				THEN 1 
			END) AS countTotalExpertises_lastYear,
		COUNT(CASE 
				WHEN ee.uploadExpertDate >= '{{RATING_START}}' 
				THEN COALESCE(ee.accept, 0)
			END) AS countAcceptedExpertises_lastYear,
		COALESCE(SUM(CASE 
			WHEN ee.uploadExpertDate >= '{{RATING_START}}' 
			THEN COALESCE(ee.secondUpload, 0)
		END), 0) AS secondUpload_lastYear,
		COALESCE(SUM(CASE WHEN ee.deleted_at >= '{{RATING_START}}'
			AND ee.uploadExpertDate IS NULL 
			AND (u.id MEMBER OF(e.declineExperts) 
			OR JSON_CONTAINS_PATH(
				e.declineExperts,
				'one',
				CONCAT('$."', u.id, '"')
			))
			THEN 1
		END), 0) AS overdues,
		COALESCE((
			SELECT ds.expert_declines
			FROM declines_since_start ds
			WHERE ds.expert_id = u.id
		), 0) AS expert_declines,
		(
            SELECT COUNT(*)
            FROM expertises e1
            WHERE u.id MEMBER OF(e1.experts) AND e1.deleted_at IS NULL AND (e1.status IS NULL OR e1.status <> {{EXCLUDED_STATUS}})
        )
        +
        (
            SELECT COUNT(*)
            FROM expertise_experts ee1
            JOIN expertises e1
            ON e1.id = ee1.expertise_id
            WHERE ee1.expert_id = u.id
            AND ee1.group_formed_at IS NULL AND ee1.deleted_at IS NULL AND e1.deleted_at IS NULL AND (e1.status IS NULL OR e1.status <> {{EXCLUDED_STATUS}})
        ) AS expert_requests,
		ROUND(AVG(CASE 
			WHEN ee.uploadExpertDate >= '{{RATING_START}}'
			THEN ee.`range`
			ELSE NULL 
		END), 3) AS criterion4,
		ROUND(AVG(CASE 
			WHEN ee.uploadExpertDate >= '{{RATING_START}}' 
			THEN CASE 
				WHEN e.object IN (1,7) AND ee.accept = 1
				THEN CASE
					WHEN ee.expertise_id IN (SELECT id FROM expertises WHERE `type` IN (3)) OR `checkType2` = 14 THEN 0.5
					WHEN ee.expertise_id IN (SELECT id FROM expertises WHERE `type` IN (1)) OR `checkType2` = 15 THEN 0.75
					ELSE ee.accept
				END	
				ELSE ee.accept
			END
			ELSE NULL
		END), 3) AS criterion5,
        COUNT(CASE
            WHEN ee.group_formed_at IS NOT NULL
             AND (COALESCE(ee.uploadExpertDate, ee.deleted_at) IS NULL
                  OR COALESCE(ee.uploadExpertDate, ee.deleted_at) >= DATE_SUB(NOW(), INTERVAL 7 DAY))
            THEN 1
        END) AS currentWeekWorkload
	FROM users u 
	LEFT JOIN (
		expertise_experts ee
		INNER JOIN expertises e
		ON e.id = ee.expertise_id AND e.deleted_at IS NULL AND (e.status IS NULL OR e.status <> {{EXCLUDED_STATUS}})
	)
	ON u.id = ee.expert_id 
	LEFT JOIN training t
	ON u.training_id = t.id
	LEFT JOIN enlarged_training et 
	ON u.enlargedTraining_id = et.id
	WHERE u.`role` = 'expert' 
	AND u.active = 1 
	AND u.status = 3 
	AND u.deleted_at IS NULL 
	AND u.inn != '' AND CAST(SUBSTRING(u.inn, 1, 2) AS UNSIGNED) != 0 AND LOWER(u.name) NOT LIKE '%тест%' AND LOWER(u.name) NOT LIKE '%test%' 
	AND COALESCE(u.workExpertise, (SELECT value FROM settings WHERE `key` IN ('max_applications_per_expert'))) > 0
	AND NOT EXISTS (
		SELECT 1 
		FROM expertise_experts ee1
		WHERE ee1.expertise_id = ?
		AND ee1.expert_id = u.id
		AND ee1.deleted_at IS NULL
	)
    AND u.id NOT IN (SELECT expert_id FROM blocked_experts)
	GROUP BY u.id
), 
experts_with_coords AS (
	SELECT
		e.*,
		CASE e.expert_region_id
			WHEN 1 THEN 44.6089
			WHEN 2 THEN 54.7355
			WHEN 3 THEN 51.8335
			WHEN 4 THEN 51.9581
			WHEN 5 THEN 42.9831
			WHEN 6 THEN 43.1667
			WHEN 7 THEN 43.4853
			WHEN 8 THEN 46.3080
			WHEN 9 THEN 44.2269
			WHEN 10 THEN 61.7850
			WHEN 11 THEN 61.6688
			WHEN 12 THEN 56.6344
			WHEN 13 THEN 54.1870
			WHEN 14 THEN 62.0278
			WHEN 15 THEN 43.0241
			WHEN 16 THEN 55.7963
			WHEN 17 THEN 51.7191
			WHEN 18 THEN 56.8527
			WHEN 19 THEN 53.7224
			WHEN 20 THEN 43.3180
			WHEN 21 THEN 56.1439
			WHEN 22 THEN 53.3561
			WHEN 23 THEN 45.0355
			WHEN 24 THEN 56.0153
			WHEN 25 THEN 43.1332
			WHEN 26 THEN 45.0445
			WHEN 27 THEN 48.4827
			WHEN 28 THEN 50.2907
			WHEN 29 THEN 64.5473
			WHEN 30 THEN 46.3476
			WHEN 31 THEN 50.5974
			WHEN 32 THEN 53.2434
			WHEN 33 THEN 56.1290
			WHEN 34 THEN 48.7071
			WHEN 35 THEN 59.2205
			WHEN 36 THEN 51.6615
			WHEN 37 THEN 57.0004
			WHEN 38 THEN 52.2864
			WHEN 39 THEN 54.7104
			WHEN 40 THEN 54.5140
			WHEN 41 THEN 53.0376
			WHEN 42 THEN 55.3547
			WHEN 43 THEN 58.6036
			WHEN 44 THEN 57.7677
			WHEN 45 THEN 55.4410
			WHEN 46 THEN 51.7304
			WHEN 47 THEN 59.9391
			WHEN 48 THEN 52.6088
			WHEN 49 THEN 59.5682
			WHEN 50 THEN 55.7558
			WHEN 51 THEN 68.9707
			WHEN 52 THEN 56.3269
			WHEN 53 THEN 58.5228
			WHEN 54 THEN 55.0084
			WHEN 55 THEN 54.9893
			WHEN 56 THEN 51.7682
			WHEN 57 THEN 52.9703
			WHEN 58 THEN 53.1951
			WHEN 59 THEN 58.0105
			WHEN 60 THEN 57.8194
			WHEN 61 THEN 47.2225
			WHEN 62 THEN 54.6293
			WHEN 63 THEN 53.1959
			WHEN 64 THEN 51.5336
			WHEN 65 THEN 46.9591
			WHEN 66 THEN 56.8380
			WHEN 67 THEN 54.7826
			WHEN 68 THEN 52.7213
			WHEN 69 THEN 56.8587
			WHEN 70 THEN 56.4846
			WHEN 71 THEN 54.1931
			WHEN 72 THEN 57.1530
			WHEN 73 THEN 54.3142
			WHEN 74 THEN 55.1600
			WHEN 75 THEN 52.0339
			WHEN 76 THEN 57.6261
			WHEN 77 THEN 55.7558
			WHEN 78 THEN 59.9391
			WHEN 79 THEN 48.7947
			WHEN 80 THEN 67.6381
			WHEN 81 THEN 61.0032
			WHEN 82 THEN 64.7364
			WHEN 83 THEN 66.5299
			WHEN 84 THEN 47.8388
			WHEN 85 THEN 44.9521
			WHEN 86 THEN 44.6167
			WHEN 87 THEN 48.0159
			WHEN 88 THEN 48.5740
			WHEN 89 THEN 46.6354
		END AS expert_lon,
		CASE e.expert_region_id
			WHEN 1 THEN 40.1005
			WHEN 2 THEN 55.9917
			WHEN 3 THEN 107.5841
			WHEN 4 THEN 85.9603
			WHEN 5 THEN 47.5047
			WHEN 6 THEN 44.8167
			WHEN 7 THEN 43.6071
			WHEN 8 THEN 44.2558
			WHEN 9 THEN 42.0465
			WHEN 10 THEN 34.3469
			WHEN 11 THEN 50.8365
			WHEN 12 THEN 47.8998
			WHEN 13 THEN 45.1839
			WHEN 14 THEN 129.7315
			WHEN 15 THEN 44.6905
			WHEN 16 THEN 49.1089
			WHEN 17 THEN 94.4378
			WHEN 18 THEN 53.2115
			WHEN 19 THEN 91.4437
			WHEN 20 THEN 45.6982
			WHEN 21 THEN 47.2489
			WHEN 22 THEN 83.7636
			WHEN 23 THEN 38.9753
			WHEN 24 THEN 92.8932
			WHEN 25 THEN 131.9113
			WHEN 26 THEN 41.9691
			WHEN 27 THEN 135.0839
			WHEN 28 THEN 127.5272
			WHEN 29 THEN 40.5668
			WHEN 30 THEN 48.0302
			WHEN 31 THEN 36.5889
			WHEN 32 THEN 34.3642
			WHEN 33 THEN 40.4066
			WHEN 34 THEN 44.5169
			WHEN 35 THEN 39.8915
			WHEN 36 THEN 39.2003
			WHEN 37 THEN 40.9739
			WHEN 38 THEN 104.2807
			WHEN 39 THEN 20.4522
			WHEN 40 THEN 36.2614
			WHEN 41 THEN 158.6510
			WHEN 42 THEN 86.0873
			WHEN 43 THEN 49.6680
			WHEN 44 THEN 40.9264
			WHEN 45 THEN 65.3411
			WHEN 46 THEN 36.1926
			WHEN 47 THEN 30.3159
			WHEN 48 THEN 39.5992
			WHEN 49 THEN 150.8085
			WHEN 50 THEN 37.6173
			WHEN 51 THEN 33.0750
			WHEN 52 THEN 44.0059
			WHEN 53 THEN 31.2699
			WHEN 54 THEN 82.9357
			WHEN 55 THEN 73.3682
			WHEN 56 THEN 55.0974
			WHEN 57 THEN 36.0635
			WHEN 58 THEN 45.0183
			WHEN 59 THEN 56.2342
			WHEN 60 THEN 28.3318
			WHEN 61 THEN 39.7187
			WHEN 62 THEN 39.7396
			WHEN 63 THEN 50.1002
			WHEN 64 THEN 46.0343
			WHEN 65 THEN 142.7380
			WHEN 66 THEN 60.5975
			WHEN 67 THEN 32.0453
			WHEN 68 THEN 41.4527
			WHEN 69 THEN 35.9176
			WHEN 70 THEN 84.9476
			WHEN 71 THEN 37.6173
			WHEN 72 THEN 65.5343
			WHEN 73 THEN 48.4031
			WHEN 74 THEN 61.4006
			WHEN 75 THEN 113.4996
			WHEN 76 THEN 39.8845
			WHEN 77 THEN 37.6173
			WHEN 78 THEN 30.3159
			WHEN 79 THEN 132.9218
			WHEN 80 THEN 53.0069
			WHEN 81 THEN 69.0189
			WHEN 82 THEN 177.4835
			WHEN 83 THEN 66.6145
			WHEN 84 THEN 35.1396
			WHEN 85 THEN 34.1024
			WHEN 86 THEN 33.5254
			WHEN 87 THEN 37.8029
			WHEN 88 THEN 39.3078
			WHEN 89 THEN 32.6169
		END AS expert_lat,
		COALESCE(e.expert_requests, 0) + e.currentWeekWorkload AS currentWeekWorkloadRequests
	FROM experts e
), ee_joined AS ( 
	SELECT 
		ewc.*,
		u.*,
		CASE 
			WHEN JSON_CONTAINS(u.expert_regionExpertises, JSON_QUOTE(ewc.expertise_regionExpertise)) THEN 1
			ELSE 2
		END	AS regionExpertise_sort,
		6371 * 2 * ATAN2(SQRT(SIN(RADIANS(u.expert_lat - ewc.expertise_lat)/2) * SIN(RADIANS(u.expert_lat - ewc.expertise_lat)/2) + 
			COS(RADIANS(ewc.expertise_lat)) * COS(RADIANS(u.expert_lat)) * SIN(RADIANS(u.expert_lon - ewc.expertise_lon)/2) * 
			SIN(RADIANS(u.expert_lon - ewc.expertise_lon)/2)), SQRT(1-SIN(RADIANS(u.expert_lat - ewc.expertise_lat)/2) * SIN(RADIANS(u.expert_lat - ewc.expertise_lat)/2) + 
			COS(RADIANS(ewc.expertise_lat)) * COS(RADIANS(u.expert_lat)) * 
			SIN(RADIANS(u.expert_lon - ewc.expertise_lon)/2) * SIN(RADIANS(u.expert_lon - ewc.expertise_lon)/2))) AS region_distance_km,
		CASE 
			WHEN JSON_CONTAINS(u.experienceExpertise, JSON_QUOTE(ewc.experienceExpertise_direction)) THEN 1
			ELSE 0
		END AS 	experienceExpertise_rate,
		CAST(CASE 
			WHEN u.desiredWeekWorkload > 0 THEN u.desiredWeekWorkload - u.currentWeekWorkloadRequests
			ELSE 0
		END AS FLOAT) AS possibleWeekWorkload,
		CASE 
			WHEN MAX(u.countExpertise) OVER(PARTITION BY ewc.expertise_id) > 0
			THEN u.countExpertise / MAX(u.countExpertise) OVER(PARTITION BY ewc.expertise_id)
			ELSE 0
		END AS countExpertise_rate,
		ROUND(CASE 
			WHEN u.countAcceptedExpertises_lastYear > 0 AND u.countAcceptedExpertises_lastYear <= 5 THEN 0.25
			WHEN u.countAcceptedExpertises_lastYear > 5 AND u.countAcceptedExpertises_lastYear <= 10 THEN 0.5
			WHEN u.countAcceptedExpertises_lastYear > 10 AND u.countAcceptedExpertises_lastYear <= 15 THEN 0.75
			WHEN u.countAcceptedExpertises_lastYear > 15 THEN 1
			ELSE NULL
		END, 3) AS criterion1,	
		ROUND(CASE 
			WHEN u.countTotalExpertises_lastYear > 0
			THEN (u.countTotalExpertises_lastYear - u.overdues) / u.countTotalExpertises_lastYear
			ELSE NULL
		END, 3) AS criterion2,
		ROUND(CASE 
			WHEN u.countTotalExpertises_lastYear > 0
			THEN 1
			ELSE NULL
		END, 3) AS criterion3,
		CASE 
			WHEN (u.countTotalExpertises_lastYear + u.expert_declines) > 0
			THEN (u.countTotalExpertises_lastYear) / (u.countTotalExpertises_lastYear + u.expert_declines)
			ELSE 0
		END AS declines_rate,
		CASE 
			WHEN MAX(u.experience) OVER(PARTITION BY ewc.expertise_id) > 0
			THEN u.experience / MAX(u.experience) OVER(PARTITION BY ewc.expertise_id)	
			ELSE 0
		END AS experience_rate,
		CASE 
			WHEN MAX(u.academicTitleExperience) OVER(PARTITION BY ewc.expertise_id) > 0
			THEN u.academicTitleExperience / MAX(u.academicTitleExperience) OVER(PARTITION BY ewc.expertise_id)
			ELSE 0
		END AS academicTitleExperience_rate,
		CASE 
			WHEN MAX(u.degreeExperience) OVER(PARTITION BY ewc.expertise_id) > 0
			THEN u.degreeExperience / MAX(u.degreeExperience) OVER(PARTITION BY ewc.expertise_id)
			ELSE 0
		END AS degreeExperience_rate,
		CASE 
			WHEN MAX(u.education) OVER(PARTITION BY ewc.expertise_id) > 0
			THEN u.education / MAX(u.education) OVER(PARTITION BY ewc.expertise_id)
			ELSE 0
		END AS education_rate,
		CASE 
			WHEN MAX(u.publication + u.monographs) OVER(PARTITION BY ewc.expertise_id)
			THEN (u.publication + u.monographs) / MAX(u.publication + u.monographs) OVER(PARTITION BY ewc.expertise_id)
			ELSE 0
		END AS pubMon_rate,
		CASE
			WHEN MAX(u.countPublications + u.countMonographs) OVER(PARTITION BY ewc.expertise_id)
			THEN (u.countPublications + u.countMonographs) / MAX(u.countPublications + u.countMonographs) OVER(PARTITION BY ewc.expertise_id) 
			ELSE 0
		END AS countPubMon_rate
	FROM expertise_with_coords ewc
	LEFT JOIN experts_with_coords u
	ON (JSON_CONTAINS(u.directions, JSON_QUOTE(ewc.expertise_direction)) OR JSON_CONTAINS(u.directions, JSON_QUOTE(ewc.expertise_monitoring))) 
	AND (ewc.expertise_regionExpertise IN ('Экспертиза отчетов') OR JSON_CONTAINS(u.expert_regionExpertises, JSON_QUOTE(ewc.expertise_regionExpertise))) 
	AND ((ewc.expertise_examination = 1 AND ewc.expertise_examination = u.expert_examination) 
		OR ewc.expertise_examination IS NULL 
		OR ewc.expertise_examination != 1) 	
	AND NOT ((u.expert_id MEMBER OF(ewc.declineExperts))
		OR JSON_CONTAINS_PATH(
			ewc.declineExperts,
			'one',
			CONCAT('$."', u.expert_id, '"')
		))
	AND NOT (u.expert_id MEMBER OF(ewc.requestExperts))
)
SELECT 
	*,
	CASE 
		WHEN expertise_examination = 1 AND (MAX(region_distance_km) OVER(PARTITION BY expertise_id)) > 0
		THEN 1 - region_distance_km / MAX(region_distance_km) OVER(PARTITION BY expertise_id)
		ELSE 1
	END AS distance_rate,
	ROUND((0.2 * criterion1 + 0.1 * criterion2 + 0.1 * criterion3 + 0.4 * criterion4 + 0.2 * criterion5), 4) AS criterion_rating,
	ROUND(COALESCE((0.2 * criterion1 + 0.1 * criterion2 + 0.1 * criterion3 + 0.4 * criterion4 + 0.2 * criterion5), 1), 4) AS criterion_rating_for_model,
	CASE WHEN benefitExpertisesCount = 0 THEN 0 ELSE 1 END AS is_newbie,
	CAST((declines_rate + personal_block + education_rate + experience_rate 
	+ degreeExperience_rate	+ academicTitleExperience_rate + pubMon_rate 
	+ countPubMon_rate + experienceExpertise_rate + countExpertise_rate 
	) / 10 AS FLOAT) AS avg_rating
FROM ee_joined;